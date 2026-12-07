//! JSON (as the interceptor sends it) → Dogwood [`Value`], typed by the action schema.
//!
//! The policy is validated against the action schema, so the event must hold what the
//! schema declares — at every depth. [`SchemaTypes`] reads the installed schema and follows
//! a place's declared type through type aliases, sets and the fields of objects (the
//! generator declares an object argument as an entity type with a shape, a string `enum`
//! as an enum entity type):
//!
//! * `Long` (JSON Schema `integer`), `decimal` (`number`), `Bool`, `String`, an enum and a
//!   `Set<…>` each hold a value of that type. What a caller wrote under another JSON type
//!   is read the way pydantic's lax mode reads it for a tool — `"13"`, `13.0` and `true`
//!   are the `Long`s 13, 13 and 1; `"true"` and `1` are `true` — because that is the
//!   value a tool built on it acts on (and never where a tool built on something else
//!   would read another value: no `1_000`, and for a `Bool` none of pydantic's words —
//!   `"yes"`, `"on"`, `"no"`, `"off"`, `"True"`). A `String` and an enum take a string and
//!   nothing else.
//! * Where the schema declares none of these (an argument the tool does not declare, a
//!   free-form object) a value keeps its JSON type; a number is read by its
//!   writing: an integer is a `Long`, anything else a `decimal`.
//! * A record is an object. A field declared with several types (`anyOf`, a nullable) is
//!   a record of `typeChoice<n>` in the schema: the value goes under the one member that
//!   could take it (`choice`), and has no Cedar form where more than one could.
//!
//! **A value that cannot be given its type is never passed over in silence, and never
//! handed to a policy under another type.** A fraction or a value beyond i64 where a
//! `Long` is declared, a number beyond the decimal range or with more than four fraction
//! digits (Cedar's decimal has four; rounding would decide on another number than the tool
//! receives), a string that is no number, a value outside its enum: the argument that
//! holds it has no Cedar form. It is left out of the event AND reported in [`Unfits`], and
//! no rule that reads the argument may decide on such an event (`Shard::decide` answers an
//! evaluation error — a deny — when an installed statement reads it, `reads.rs`; a
//! recorded event keeps the call and its audit line names the argument). Where no
//! statement reads the argument, its absence changes no decision.
//! Leaving the key out without saying so would only fail closed for a required
//! field: an optional one has to be read behind `has` (the validator refuses the policy
//! otherwise), so a missing key turns a cap such as
//! `context.input has cents && context.input.cents > 100000` into "condition false" and
//! lets through exactly the call it was written to stop. Handing the value over under its
//! JSON type fails closed only for an ordering: `==` and `.contains()` just do not match.
//!
//! JSON `null` alone means "not provided" — but among the elements of a set whose element
//! type the schema declares it is no element, and the set has no Cedar form.

use std::collections::BTreeMap;
use std::fmt;

use dogwood_language::Value;
use serde_json::{Map, Value as Json};

/// A field whose value has no Cedar form of the type its place in the schema calls for.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Unfit {
    /// dotted path of the field (`input.cents`) — never the value
    pub path: String,
    pub reason: &'static str,
}

impl fmt::Display for Unfit {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}: {}", self.path, self.reason)
    }
}

/// What of one event has no Cedar form. Bounded: the first [`Unfits::SHOWN`] are kept, the
/// rest counted — the caller writes the arguments, and with them how many there are.
#[derive(Debug, Default)]
pub struct Unfits {
    /// how many unfit values were met (the conversion asks whether any was, below a value)
    seen: usize,
    /// the unfit values, each path and reason once
    first: Vec<Unfit>,
    count: usize,
    /// the fields of the call left out of the event (`input.memo`), each once
    fields: Vec<String>,
    field_count: usize,
    last_field: String,
}

impl Unfits {
    pub const SHOWN: usize = 8;
    /// The longest path quoted: an undeclared key is the caller's text.
    const PATH_SHOWN: usize = 200;

    pub fn is_empty(&self) -> bool {
        self.count == 0
    }

    fn push(&mut self, path: &[String], reason: &'static str) {
        // A path is read by people and by programs (the denial's `[reason]`, a log line).
        // Its first two segments are the group and the argument — the caller's own text
        // where the tool does not declare the argument — so only what a name is made of is
        // kept, and no more than PATH_SHOWN of it.
        let shown = |segments: &[String]| {
            let segment = |s: &String| s.chars().map(|c| if name_char(c) { c } else { '?' }).collect::<String>();
            let path = segments.iter().map(segment).collect::<Vec<_>>().join(".");
            match path.char_indices().nth(Self::PATH_SHOWN) {
                Some((end, _)) => format!("{}…", &path[..end]),
                None => path,
            }
        };
        self.seen += 1;
        let unfit = Unfit { path: shown(path), reason };
        // the elements of one set share its path: each reason is said once
        if !self.first.contains(&unfit) {
            self.count += 1;
            if self.first.len() < Self::SHOWN {
                self.first.push(unfit);
            }
        }
        // the values of one field are converted one after the other
        let field = shown(&path[..path.len().min(2)]);
        if field != self.last_field {
            self.field_count += 1;
            if self.fields.len() < Self::SHOWN {
                self.fields.push(field.clone());
            }
            self.last_field = field;
        }
    }

    /// The arguments `sent` (one group of a call) holds that `typed` does not — left out
    /// of the event, whoever reads them — named as [`arguments`](Self::arguments) names
    /// them, in the order they were sent. `null` is not an argument that was left out.
    pub fn left_out(group: &str, sent: &Map<String, Json>, typed: &BTreeMap<String, Value>) -> Vec<String> {
        let mut out = Unfits::default();
        for (key, _) in sent.iter().filter(|(key, item)| !item.is_null() && !typed.contains_key(*key)) {
            out.push(&[group.to_string(), key.clone()], "");
        }
        out.arguments()
    }

    fn and_more(mut shown: Vec<String>, count: usize) -> Vec<String> {
        if count > shown.len() {
            shown.push(format!("… and {} more", count - shown.len()));
        }
        shown
    }

    /// `"<path>: <why>"` per unfit value, for the decision's `errors`: the path and a
    /// fixed phrase, never the value.
    pub fn messages(&self) -> Vec<String> {
        Self::and_more(self.first.iter().map(Unfit::to_string).collect(), self.count)
    }

    /// Why `argument` of `group` has no Cedar form: the reason of its first unfit value —
    /// `None` when it is not among the [`SHOWN`](Self::SHOWN) that are kept.
    pub fn reason_of(&self, group: &str, argument: &str) -> Option<&'static str> {
        let shown: String = argument.chars().map(|c| if name_char(c) { c } else { '?' }).collect();
        let (field, below) = (format!("{group}.{shown}"), format!("{group}.{shown}."));
        self.first.iter().find(|unfit| unfit.path == field || unfit.path.starts_with(&below)).map(|unfit| unfit.reason)
    }

    /// The fields the event is without (`<group>.<argument>`, as the decision line's
    /// `input_keys` names arguments — never a key from inside one), for its audit line.
    pub fn arguments(&self) -> Vec<String> {
        Self::and_more(self.fields.clone(), self.field_count)
    }
}

/// What a field name is written with (the generator takes no other for a declared one;
/// a `.` separates the fields of a path).
pub(crate) const fn name_char(c: char) -> bool {
    c.is_ascii_alphanumeric() || matches!(c, '_' | '-')
}

const NOT_A_LONG: &str = "not a Long (a whole number within i64)";
const NOT_A_DECIMAL: &str = "not a decimal (a number within ±922337203685477 with at most four fraction digits)";
const NOT_A_BOOL: &str = "not a Bool (true, false, 1 or 0)";
const NOT_A_STRING: &str = "not a String";
const NOT_A_CHOICE: &str = "not one of the declared values";
const NOT_A_SET: &str = "not a set (an array)";
const NOT_A_NUMBER: &str = "a number neither a Long nor a decimal can hold";
const NULL_IN_AN_ARRAY: &str = "a null among the elements of a set";
const NOT_AN_OBJECT: &str = "not an object";
const SEVERAL_TYPES: &str = "not certainly one of the types it is declared with (anyOf)";
pub(crate) const NOT_CARRIED: &str = "not carried (not a value JSON can hold, too large or too deeply nested)";
/// … of a field whose own reason was not kept (more unfit values than are listed)
pub(crate) const NO_FORM: &str = "no value of its declared type";

/// What the interceptor sends in the place of a value it cannot send — `NaN`, a megabyte,
/// nesting without end (contract amendment 15): the largest double, a number no Cedar
/// type holds. Whoever writes it gets the same answer.
pub(crate) const UNCARRIED: f64 = f64::MAX;
/// The name under which the interceptor sends the marker when it had to leave fields of a
/// tool's answer out to send the event at all (`fit`): no name. Which fields went is not
/// said, so every field of that answer is one the engine could not read (`unread.rs`). An
/// engine that does not know the marker reads an undeclared field it cannot carry, and
/// records the event without it.
pub(crate) const SHORTENED: &str = "";

/// A string `enum` of the tool's schema: the enum entity type the generator declared.
#[derive(Debug)]
struct Choices {
    /// the entity type, namespace-qualified (`AgentCore::bank___pay_Input_kind`)
    entity_type: String,
    values: Vec<String>,
}

/// What the schema says of one place.
#[derive(Clone, Copy)]
enum Ty<'a> {
    Long,
    Decimal,
    Bool,
    String,
    Choice(&'a Choices),
    /// a set of the element type (as the schema writes it)
    Set(&'a Json),
    /// a record, or an entity type with a shape: its attributes
    Record(&'a Map<String, Json>),
    /// none of the above: a value keeps its JSON type
    Undeclared,
}

/// The types of one installed action schema, in Cedar's JSON schema form: what each
/// action's `context` holds, and the common types and entity types it refers to. Names
/// are kept bare and namespace-qualified alike: the generated schema has one namespace.
#[derive(Debug, Default)]
pub struct SchemaTypes {
    /// common type name → its definition
    common: BTreeMap<String, Json>,
    /// entity type name → the attributes of its shape (none for a bare entity)
    shapes: BTreeMap<String, Map<String, Json>>,
    /// enum entity type name → its values
    choices: BTreeMap<String, Choices>,
    /// action id → the attributes of its context (`input`, `output`, …)
    contexts: BTreeMap<String, Map<String, Json>>,
}

/// How deep a chain of type aliases is followed (the schema cannot be cyclic there; a
/// bound keeps a malformed one from looping).
const ALIAS_DEPTH: usize = 32;

impl SchemaTypes {
    /// From the `.cedarschema` text the engine installed.
    pub fn from_cedarschema(text: &str) -> Result<Self, String> {
        let (fragment, _warnings) =
            cedar_policy::SchemaFragment::from_cedarschema_str(text).map_err(|e| format!("action schema: {e}"))?;
        let json = fragment.to_json_value().map_err(|e| format!("action schema: {e}"))?;
        Ok(Self::from_json(&json))
    }

    fn from_json(schema: &Json) -> Self {
        let mut out = SchemaTypes::default();
        let namespaces = || schema.as_object().into_iter().flatten();
        let section = |body: &'_ Json, name: &str| body.get(name).and_then(Json::as_object).cloned().unwrap_or_default();
        for (namespace, body) in namespaces() {
            let qualified = |name: &str| match namespace.is_empty() {
                true => name.to_string(),
                false => format!("{namespace}::{name}"),
            };
            // a definition is reachable by its bare name and by its qualified one
            let names = |name: &str| [name.to_string(), qualified(name)];
            for (name, ty) in section(body, "commonTypes") {
                out.common.extend(names(&name).map(|name| (name, ty.clone())));
            }
            for (name, entity) in section(body, "entityTypes") {
                if let Some(values) = entity.get("enum").and_then(Json::as_array) {
                    let values: Vec<String> = values.iter().filter_map(Json::as_str).map(String::from).collect();
                    out.choices.extend(names(&name).map(|key| {
                        (key, Choices { entity_type: qualified(&name), values: values.clone() })
                    }));
                } else {
                    let shape = entity.pointer("/shape/attributes").and_then(Json::as_object).cloned().unwrap_or_default();
                    out.shapes.extend(names(&name).map(|name| (name, shape.clone())));
                }
            }
        }
        // contexts last: they refer to the common types of the whole schema
        for (_, body) in namespaces() {
            for (id, action) in section(body, "actions") {
                let context = match action.pointer("/appliesTo/context").map(|ty| out.resolve(ty)) {
                    Some(Ty::Record(attributes)) => attributes.clone(),
                    _ => continue,
                };
                out.contexts.insert(id, context);
            }
        }
        out
    }

    /// The type a schema type expression names. Cedar resolves a name as a common type,
    /// then an entity type, then a primitive or extension type.
    fn resolve<'a>(&'a self, ty: &'a Json) -> Ty<'a> {
        let mut ty = ty;
        for _ in 0..ALIAS_DEPTH {
            let kind = ty.get("type").and_then(Json::as_str).unwrap_or_default();
            // `{"type": "EntityOrCommon" | "Entity" | "Extension", "name": N}`, or a bare
            // `{"type": N}` naming a primitive or a common type
            let name = match kind {
                "Record" => return ty.get("attributes").and_then(Json::as_object).map_or(Ty::Undeclared, Ty::Record),
                "Set" => return ty.get("element").map_or(Ty::Undeclared, Ty::Set),
                "EntityOrCommon" | "Entity" | "Extension" => ty.get("name").and_then(Json::as_str).unwrap_or_default(),
                bare => bare,
            };
            let (entity_only, extension_only) = (kind == "Entity", kind == "Extension");
            if !entity_only && !extension_only {
                if let Some(definition) = self.common.get(name) {
                    ty = definition;
                    continue;
                }
            }
            if !extension_only {
                if let Some(choices) = self.choices.get(name) {
                    return Ty::Choice(choices);
                }
                if let Some(shape) = self.shapes.get(name) {
                    return Ty::Record(shape);
                }
            }
            if entity_only {
                return Ty::Undeclared;
            }
            return match name.strip_prefix("__cedar::").unwrap_or(name) {
                "Long" => Ty::Long,
                "decimal" => Ty::Decimal,
                "Bool" | "Boolean" if !extension_only => Ty::Bool,
                "String" if !extension_only => Ty::String,
                _ => Ty::Undeclared,
            };
        }
        Ty::Undeclared
    }

    /// The fields of `group` (`input` / `output`) of a call of `action`, each as the Cedar
    /// value its declared type calls for. A field with no Cedar form is absent from the
    /// result and named in `unfits`.
    pub fn fields(&self, action: &str, group: &str, json: &Map<String, Json>, unfits: &mut Unfits) -> BTreeMap<String, Value> {
        self.fields_sorted(action, group, json, std::slice::from_mut(unfits), |_| 0)
    }

    /// As [`fields`](Self::fields), with the unfit values of each field reported to the
    /// one of `unfits` that `which(field)` picks — the caller sorts the fields by who
    /// reads them (`reads.rs`).
    pub fn fields_sorted(
        &self,
        action: &str,
        group: &str,
        json: &Map<String, Json>,
        unfits: &mut [Unfits],
        which: impl Fn(&str) -> usize,
    ) -> BTreeMap<String, Value> {
        let declared = self.contexts.get(action).and_then(|context| context.get(group));
        let ty = declared.map_or(Ty::Undeclared, |ty| self.resolve(ty));
        let (mut out, mut path) = (BTreeMap::new(), vec![group.to_string()]);
        for (key, item) in json {
            self.field(key, item, ty, &mut path, &mut unfits[which(key)], &mut out);
        }
        out
    }

    /// The fields of an object: an unfit one is left out (and is in `unfits`), and so is
    /// a `null`.
    fn object(&self, json: &Map<String, Json>, ty: Ty<'_>, path: &mut Vec<String>, unfits: &mut Unfits) -> BTreeMap<String, Value> {
        let mut out = BTreeMap::new();
        for (key, item) in json {
            self.field(key, item, ty, path, unfits, &mut out);
        }
        out
    }

    /// One field of an object of type `ty`, into `out` when it has a Cedar form.
    fn field(&self, key: &str, item: &Json, ty: Ty<'_>, path: &mut Vec<String>, unfits: &mut Unfits, out: &mut BTreeMap<String, Value>) {
        let declared = match ty {
            Ty::Record(attributes) => attributes.get(key).map(|ty| self.resolve(ty)),
            _ => None,
        };
        // A path names what the schema declares. Beyond that, only an argument of the
        // call (the decision line lists those names anyway) and an attribute the hub
        // wrote: a key inside a free-form object, or of an output the tool does not
        // declare, is data and is never quoted.
        let named = declared.is_some() || (path.len() == 1 && path[0] != "output");
        if named {
            path.push(key.to_string());
        }
        if let Ok(Some(v)) = self.value(item, declared.unwrap_or(Ty::Undeclared), path, unfits) {
            out.insert(key.to_string(), v);
        }
        if named {
            path.pop();
        }
    }

    /// `Ok(None)` is JSON `null` — not provided. `Err` is a value with no Cedar form, by
    /// then in `unfits`. A set or an object that holds one has no Cedar form either: short
    /// of an element or a field it would be another value, so a field of the call is in
    /// the event as it was sent or not at all.
    fn value(&self, json: &Json, ty: Ty<'_>, path: &mut Vec<String>, unfits: &mut Unfits) -> Result<Option<Value>, ()> {
        if json.is_null() {
            return Ok(None);
        }
        let before = unfits.seen;
        let typed = match (ty, json) {
            (_, Json::Number(n)) if n.as_f64() == Some(UNCARRIED) => Err(NOT_CARRIED),
            (Ty::Long, _) => long(json).map(Value::Int).ok_or(NOT_A_LONG),
            (Ty::Decimal, _) => decimal(json).map(Value::Decimal).ok_or(NOT_A_DECIMAL),
            (Ty::Bool, _) => boolean(json).map(Value::Bool).ok_or(NOT_A_BOOL),
            (Ty::String, Json::String(s)) => Ok(Value::String(s.clone())),
            (Ty::String, _) => Err(NOT_A_STRING),
            (Ty::Choice(choices), Json::String(s)) if choices.values.contains(s) => {
                Ok(Value::Entity { ty: choices.entity_type.clone(), id: s.clone() })
            }
            (Ty::Choice(_), _) => Err(NOT_A_CHOICE),
            (Ty::Set(element), Json::Array(items)) => Ok(self.array(items, self.resolve(element), path, unfits)),
            (Ty::Set(_), _) => Err(NOT_A_SET),
            // a field declared with several types: the one member the value belongs to
            (Ty::Record(choices), _) if several(choices) => self.choice(json, choices, path, unfits),
            // an object argument written as a string, a number or an array is no object
            (Ty::Record(attributes), Json::Bool(_) | Json::String(_) | Json::Number(_) | Json::Array(_))
                if !attributes.is_empty() && !several(attributes) =>
            {
                Err(NOT_AN_OBJECT)
            }
            // no declared type to hold the value to: it keeps its JSON type
            (Ty::Record(_) | Ty::Undeclared, Json::Bool(b)) => Ok(Value::Bool(*b)),
            (Ty::Record(_) | Ty::Undeclared, Json::String(s)) => Ok(Value::String(s.clone())),
            (Ty::Record(_) | Ty::Undeclared, Json::Number(n)) => {
                n.as_i64().map(Value::Int).or_else(|| decimal(json).map(Value::Decimal)).ok_or(NOT_A_NUMBER)
            }
            (Ty::Record(_) | Ty::Undeclared, Json::Array(items)) => Ok(self.array(items, Ty::Undeclared, path, unfits)),
            (Ty::Record(_) | Ty::Undeclared, Json::Object(map)) => Ok(Value::Object(self.object(map, ty, path, unfits))),
            (Ty::Record(_) | Ty::Undeclared, Json::Null) => unreachable!("null is not provided"),
        };
        match typed {
            Ok(value) if unfits.seen == before => Ok(Some(value)),
            Ok(_) => Err(()),
            Err(reason) => Err(unfits.push(path, reason)),
        }
    }

    /// A value where several types are declared (`anyOf`, a nullable — pydantic's
    /// `Optional[int]`): the generator declares a record of `typeChoice<n>`, one per
    /// member, and a rule reads `….typeChoice0`. The value is put under a member only
    /// when it is certain that it is that member's:
    ///
    /// * one member besides `null` — that one (an `Optional[T]` is read as a `T`);
    /// * else the ONE member that could take the value at all.
    ///
    /// "Could take" is asked generously, because the schema the engine holds has types and
    /// nothing else: a member may carry a `pattern`, a `format`, a `minimum`, an integer
    /// `enum` the engine cannot see, and the tool's validation (pydantic's union) hands a
    /// value such a member refuses to the NEXT member that reads it — `"13"` where a
    /// lower-case word or an integer is declared is the integer. So a string that could be
    /// a number is anybody's between a `String` and a `Long`, an integer between a `Long`
    /// and a `decimal`, and anything at all beside a member the engine cannot type. Then
    /// the value has no Cedar form: a rule on one member must never be answered "not this
    /// member" for a value the tool takes for it. Put under a member, the value is read as
    /// that member's type is read everywhere else.
    ///
    /// `tests/union_choice.json` holds what the installed pydantic does with each shape
    /// (kept true to it by `backend/tests/policy_principal/test_lax_coercion.py`); the
    /// unit test below checks that the engine never puts a value under another member.
    fn choice(&self, json: &Json, choices: &Map<String, Json>, path: &mut Vec<String>, unfits: &mut Unfits) -> Result<Value, &'static str> {
        // `null` is a bare entity the generator names `Null`
        let null = |ty: &Json| ty.get("name").and_then(Json::as_str).is_some_and(|name| name == "Null" || name.ends_with("::Null"));
        let members: Vec<(&String, Ty<'_>)> =
            choices.iter().filter(|(_, ty)| !null(ty)).map(|(name, ty)| (name, self.resolve(ty))).collect();
        // whether a member of this type could take the value, whatever else it demands —
        // never narrower than what pydantic's lax mode reads for the type
        let could_take = |ty: &Ty<'_>| match ty {
            Ty::Long | Ty::Decimal => json.is_number() || json.is_boolean() || json.as_str().is_some_and(may_be_a_number),
            Ty::Bool => json.is_boolean() || json.is_number() || json.as_str().is_some_and(may_be_a_flag),
            Ty::String | Ty::Choice(_) => json.is_string(),
            Ty::Set(_) => json.is_array(),
            Ty::Record(shape) if !shape.is_empty() && !several(shape) => json.is_object(),
            // a nested choice, and a member the engine cannot type (a free-form object, a
            // `date-time`): not certain what it takes
            Ty::Record(_) | Ty::Undeclared => true,
        };
        let member = match members.as_slice() {
            [only] => only,
            _ => {
                let mut takers = members.iter().filter(|(_, ty)| could_take(ty));
                match (takers.next(), takers.next()) {
                    (Some(one), None) => one,
                    _ => return Err(SEVERAL_TYPES),
                }
            }
        };
        // read as that member's type: what is unfit there is reported as it is there
        match self.value(json, member.1, path, unfits) {
            Ok(Some(value)) => Ok(Value::Object(BTreeMap::from([(member.0.clone(), value)]))),
            // (reported by the member's own reading: `value` sees `unfits` grew)
            _ => Ok(Value::Object(BTreeMap::new())),
        }
    }

    /// The elements of an array. Where the schema declares what an element is, a `null`
    /// is none (the tool's validation takes none either): it is unfit, not skipped — the
    /// set short of it would be another set. Where it declares nothing (a free-form
    /// array, an `anyOf` element) a `null` is "not provided", as everywhere else.
    fn array(&self, items: &[Json], element: Ty<'_>, path: &mut Vec<String>, unfits: &mut Unfits) -> Value {
        let declared = !matches!(element, Ty::Record(_) | Ty::Undeclared);
        let elements = items.iter().filter_map(|item| match item {
            Json::Null if declared => {
                unfits.push(path, NULL_IN_AN_ARRAY);
                None
            }
            item => self.value(item, element, path, unfits).ok().flatten(),
        });
        Value::Array(elements.collect())
    }
}

/// Values no schema describes (the principal's attributes, written by the hub), under
/// the path `root`: each keeps its JSON type.
pub fn undeclared_fields(root: &str, json: &Map<String, Json>, unfits: &mut Unfits) -> BTreeMap<String, Value> {
    SchemaTypes::default().object(json, Ty::Undeclared, &mut vec![root.to_string()], unfits)
}

// ── what pydantic's lax mode makes of a JSON value (tests/lax_coercion.json) ──────────
//
// The engine reads a value the way the tool's own validation does, or not at all: where
// pydantic refuses, so does the engine, and where another reader could differ (whitespace
// that is not ASCII, an underscore between digits) the engine refuses.

/// Floats at or beyond 2^53 no longer tell neighbouring integers apart, so a float's
/// writing names a Long only below it (`9007199254740993.0` already reads as …992).
const EXACT_FLOAT_INTEGERS: f64 = 9_007_199_254_740_992.0;

const fn is_space(c: char) -> bool {
    matches!(c, ' ' | '\t' | '\n' | '\r' | '\x0b' | '\x0c')
}

/// One or more ASCII digits. (pydantic also reads `1_000`; a tool that is not built on it
/// reads 1, or nothing — so the engine reads no underscore.)
fn digits(text: &str) -> bool {
    !text.is_empty() && text.bytes().all(|b| b.is_ascii_digit())
}

/// Whether a record is the one the generator declares for a field of several types.
fn several(attributes: &Map<String, Json>) -> bool {
    !attributes.is_empty() && attributes.keys().all(|name| name.starts_with("typeChoice"))
}

/// Whether a string could be read as a number by ANY reader (pydantic's lax `int` and
/// `float` among them): it holds a digit of some script, or spells infinity or NaN. Far
/// more generous than [`long`] and [`decimal`], on purpose (`choice`).
fn may_be_a_number(text: &str) -> bool {
    let lower = text.to_lowercase();
    text.chars().any(char::is_numeric) || lower.contains("inf") || lower.contains("nan")
}

/// Whether a string could be read as a flag by any reader: one of pydantic's words, in
/// any casing, whatever stands around it.
fn may_be_a_flag(text: &str) -> bool {
    matches!(text.trim().to_lowercase().as_str(), "0" | "1" | "on" | "off" | "t" | "f" | "true" | "false" | "y" | "n" | "yes" | "no")
}

/// The Long a value is where a Long is declared: an integer within i64; a float with no
/// fraction, below 2^53; a string of an optional sign, digits and an optional `.0…`
/// (ASCII whitespace around it); `true` / `false` as 1 / 0.
fn long(json: &Json) -> Option<i64> {
    match json {
        Json::Number(n) => {
            if let Some(i) = n.as_i64() {
                return Some(i);
            }
            if n.is_u64() {
                return None; // an integer beyond i64
            }
            let x = n.as_f64()?;
            (x.fract() == 0.0 && x.abs() < EXACT_FLOAT_INTEGERS).then_some(x as i64)
        }
        Json::String(s) => {
            let text = s.trim_matches(is_space);
            let (negative, unsigned) = match text.strip_prefix('-') {
                Some(rest) => (true, rest),
                None => (false, text.strip_prefix('+').unwrap_or(text)),
            };
            let whole = match unsigned.split_once('.') {
                Some((whole, zeros)) if !zeros.is_empty() && zeros.bytes().all(|b| b == b'0') => whole,
                Some(_) => return None,
                None => unsigned,
            };
            // parsed with its sign: i64::MIN has no positive counterpart
            let sign = if negative { "-" } else { "" };
            digits(whole).then(|| format!("{sign}{whole}").parse().ok()).flatten()
        }
        Json::Bool(b) => Some(i64::from(*b)),
        _ => None,
    }
}

/// The decimal a value is where a decimal is declared: a number; a string of a number
/// (sign, digits, fraction, exponent); `true` / `false` as 1.0 / 0.0.
fn decimal(json: &Json) -> Option<String> {
    match json {
        Json::Number(n) => decimal_text(n.as_f64()?),
        Json::String(s) => {
            let text = s.trim_matches(is_space);
            let unsigned = text.strip_prefix(['+', '-']).unwrap_or(text);
            let (mantissa, exponent) = match unsigned.split_once(['e', 'E']) {
                Some((mantissa, exponent)) => (mantissa, Some(exponent.strip_prefix(['+', '-']).unwrap_or(exponent))),
                None => (unsigned, None),
            };
            let (whole, fraction) = match mantissa.split_once('.') {
                Some((whole, fraction)) => (whole, fraction),
                None => (mantissa, ""),
            };
            // `5.`, `.5` and `5` are numbers; `.` is not
            let part = |p: &str| p.is_empty() || digits(p);
            let written = part(whole) && part(fraction) && !(whole.is_empty() && fraction.is_empty())
                && exponent.is_none_or(digits);
            if !written {
                return None;
            }
            decimal_text(text.parse().ok()?)
        }
        Json::Bool(b) => Some(if *b { "1.0" } else { "0.0" }.to_string()),
        _ => None,
    }
}

/// The Bool a value is where a Bool is declared: `true` / `false`; the numbers 1 / 0; the
/// texts `"true"` `"false"` `"1"` `"0"`, in exactly that writing. pydantic's lax mode reads
/// more (`yes`, `on`, `t`, `y`, `no`, `off`, `f`, `n`, any casing), but a tool that looks
/// at the string itself reads those its own way — `"no"` is a non-empty string — and the
/// engine does not know which tool it decides for: a word is not a Bool.
fn boolean(json: &Json) -> Option<bool> {
    match json {
        Json::Bool(b) => Some(*b),
        Json::Number(n) => match n.as_f64()? {
            x if x == 1.0 => Some(true),
            x if x == 0.0 => Some(false),
            _ => None,
        },
        Json::String(s) => match s.as_str() {
            "true" | "1" => Some(true),
            "false" | "0" => Some(false),
            _ => None,
        },
        _ => None,
    }
}

/// A float as a Cedar decimal literal (`420` → `"420.0"`): finite, within
/// ±922337203685477, and written — as the shortest text that reads back as this float,
/// which is what a tool is sent — with at most four fraction digits. `None` otherwise:
/// rounding to four digits would let a policy decide on another number than the tool
/// receives.
fn decimal_text(x: f64) -> Option<String> {
    if !x.is_finite() || x.abs() > 922_337_203_685_477.0 {
        return None;
    }
    let text = format!("{}", x + 0.0); // never an exponent; `+ 0.0`: one zero, without a sign
    match text.split_once('.') {
        Some((_, fraction)) if fraction.len() <= 4 => Some(text),
        Some(_) => None,
        None => Some(text + ".0"),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// One tool whose arguments cover every way the generator declares a type.
    const TOOLS: &str = r##"{"tools": [{"name": "bank___pay", "description": "pay",
      "inputSchema": {"type": "object", "required": ["name"],
        "$defs": {"Cents": {"type": "integer"}, "Money": {"type": "number"},
                  "Kind": {"type": "string", "enum": ["wire", "cash"]}},
        "properties": {
          "name": {"type": "string"},
          "cents": {"type": "integer"},
          "amount": {"type": "number"},
          "force": {"type": "boolean"},
          "kind": {"type": "string", "enum": ["wire", "cash", "has space", ""]},
          "ref_cents": {"$ref": "#/$defs/Cents"},
          "ref_money": {"$ref": "#/$defs/Money"},
          "ref_kind": {"$ref": "#/$defs/Kind"},
          "batch": {"type": "array", "items": {"type": "integer"}},
          "rates": {"type": "array", "items": {"type": "number"}},
          "flags": {"type": "array", "items": {"type": "boolean"}},
          "tags": {"type": "array", "items": {"type": "string"}},
          "kinds": {"type": "array", "items": {"type": "string", "enum": ["wire", "cash"]}},
          "grid": {"type": "array", "items": {"type": "array", "items": {"type": "integer"}}},
          "memo": {"type": "object", "properties": {
            "account": {"type": "integer"},
            "note": {"type": "string"},
            "kind": {"type": "string", "enum": ["wire", "cash"]},
            "codes": {"type": "array", "items": {"type": "integer"}},
            "geo": {"type": "object", "properties": {"lat": {"type": "number"}}}}},
          "lines": {"type": "array", "items": {"type": "object", "properties": {
            "qty": {"type": "integer"}, "price": {"type": "number"}}}},
          "either": {"anyOf": [{"type": "integer"}, {"type": "string"}]},
          "free": {"type": "object"}}},
      "outputSchema": {"type": "object", "properties": {
        "balance": {"type": "integer"}, "rate": {"type": "number"}, "ok": {"type": "boolean"}}}}]}"##;

    fn types() -> &'static SchemaTypes {
        static TYPES: std::sync::OnceLock<SchemaTypes> = std::sync::OnceLock::new();
        TYPES.get_or_init(|| SchemaTypes::from_cedarschema(&crate::schema::action_schema(TOOLS).unwrap()).unwrap())
    }

    /// `{field: <text>}` as the `input` of the tool — the JSON text a caller would write.
    /// The value of the field (`None`: left out), and what was reported unfit.
    fn field(field: &str, text: &str) -> (Option<Value>, Vec<String>) {
        let json: Json = serde_json::from_str(&format!("{{\"{field}\": {text}}}")).unwrap();
        let mut unfits = Unfits::default();
        let mut fields = types().fields("bank___pay", "input", json.as_object().unwrap(), &mut unfits);
        (fields.remove(field), unfits.messages())
    }

    fn fit(name: &str, text: &str) -> Value {
        let (value, unfit) = field(name, text);
        assert_eq!(unfit, Vec::<String>::new(), "{name}: {text}");
        value.unwrap_or_else(|| panic!("{name}: {text} was left out"))
    }

    fn unfit(name: &str, text: &str) -> Vec<String> {
        let (value, unfit) = field(name, text);
        assert_eq!(value, None, "{name}: {text} must not be in the event");
        assert!(!unfit.is_empty(), "{name}: {text} was left out without a word");
        unfit
    }

    fn ints(items: &[i64]) -> Value {
        Value::Array(items.iter().copied().map(Value::Int).collect())
    }

    fn dec(text: &str) -> Value {
        Value::Decimal(text.into())
    }

    fn text(text: &str) -> Value {
        Value::String(text.into())
    }

    fn choice(ty: &str, id: &str) -> Value {
        Value::Entity { ty: format!("AgentCore::bank___pay_Input_{ty}"), id: id.into() }
    }

    fn object<const N: usize>(fields: [(&str, Value); N]) -> Value {
        Value::Object(fields.into_iter().map(|(k, v)| (k.to_string(), v)).collect())
    }

    #[test]
    fn values_follow_the_declared_type() {
        let json = serde_json::json!({"cents": 1234, "amount": 420, "name": "x", "force": true,
            "kind": "wire", "skip": null});
        let mut unfits = Unfits::default();
        let map = types().fields("bank___pay", "input", json.as_object().unwrap(), &mut unfits);
        assert_eq!(map["cents"], Value::Int(1234));
        assert_eq!(map["amount"], dec("420.0"));
        assert_eq!(map["name"], text("x"));
        assert_eq!(map["force"], Value::Bool(true));
        assert_eq!(map["kind"], choice("kind", "wire"));
        assert!(!map.contains_key("skip"));
        assert!(unfits.is_empty());
        // the output group has its own types
        let json = serde_json::json!({"balance": 7.0, "rate": 7, "ok": "true"});
        let map = types().fields("bank___pay", "output", json.as_object().unwrap(), &mut unfits);
        assert_eq!((&map["balance"], &map["rate"], &map["ok"]), (&Value::Int(7), &dec("7.0"), &Value::Bool(true)));
    }

    /// `tests/lax_coercion.json`: what pydantic's lax mode makes of a JSON value where an
    /// int / float / bool / str is declared (`lax`, kept true to the installed pydantic by
    /// `backend/tests/policy_principal/test_lax_coercion.py`), and the Cedar value the
    /// engine gives it (`engine`; `null`: no Cedar form).
    #[test]
    fn a_value_is_read_as_pydantic_reads_it_or_not_at_all() {
        let rows: Vec<Json> = serde_json::from_str(include_str!("../tests/lax_coercion.json")).unwrap();
        assert!(rows.len() > 350);
        for row in rows {
            // the argument of the tool declared as the row's type, and the Cedar value expected
            let (name, expected) = match (row["type"].as_str().unwrap(), &row["engine"]) {
                ("int", n) => ("cents", n.as_i64().map(Value::Int)),
                ("float", d) => ("amount", d.as_str().map(dec)),
                ("bool", b) => ("force", b.as_bool().map(Value::Bool)),
                ("str", s) => ("name", s.as_str().map(text)),
                ("list[int]", l) => ("batch", l.as_array().map(|items| {
                    ints(&items.iter().map(|n| n.as_i64().unwrap()).collect::<Vec<_>>())
                })),
                ("literal", s) => ("kind", s.as_str().map(|id| choice("kind", id))),
                other => panic!("{other:?}"),
            };
            let input = row["input"].as_str().unwrap();
            let (value, unfit) = field(name, input);
            assert_eq!(value, expected, "{name} <- {input}");
            assert_eq!(unfit.is_empty(), expected.is_some(), "{name} <- {input}: {unfit:?}");
            // the engine never reads what pydantic refuses
            assert!(expected.is_none() || !row["lax"].is_null(), "{name} <- {input}");
        }
    }

    #[test]
    fn a_long_is_an_integer_however_it_is_written() {
        for (text, long) in [
            ("500000", 500_000),
            ("500000.0", 500_000),
            ("5e5", 500_000),
            ("\"500000\"", 500_000),
            ("\" +500000.00 \"", 500_000),
            ("true", 1),
            ("-0", 0),
            ("-0.0", 0),
            ("9223372036854775807", i64::MAX),
            ("-9223372036854775808", i64::MIN),
            ("\"-9223372036854775808\"", i64::MIN),
            ("9007199254740991.0", 9_007_199_254_740_991),
            ("-9007199254740991.0", -9_007_199_254_740_991),
        ] {
            assert_eq!(fit("cents", text), Value::Int(long), "{text}");
            assert_eq!(fit("ref_cents", text), Value::Int(long), "an alias of Long: {text}");
        }
    }

    #[test]
    fn what_is_not_a_long_is_reported_and_never_just_a_missing_key() {
        for text in [
            "500000.5",
            "1e-7",
            "1e19",
            "-1e19",
            "9223372036854775808",
            "-9223372036854775809",
            "18446744073709551615",
            "123456789012345678901234567890",
            // floats from 2^53 on: the text may have meant a neighbouring integer
            "9007199254740992.0",
            "9007199254740993.0",
            "9223372036854775807.0",
            "\"500000.5\"",
            "\"5e5\"",
            "\"9223372036854775808\"",
            "\"500_000\"",
            "\"thirteen\"",
            "\"\"",
            "[13]",
            "{\"n\": 13}",
        ] {
            assert_eq!(unfit("cents", text), [format!("input.cents: {NOT_A_LONG}")], "{text}");
            assert_eq!(unfit("ref_cents", text), [format!("input.ref_cents: {NOT_A_LONG}")], "{text}");
        }
    }

    #[test]
    fn a_decimal_is_within_the_cedar_range_and_never_rounded() {
        for name in ["amount", "ref_money"] {
            assert_eq!(fit(name, "500"), dec("500.0"));
            assert_eq!(fit(name, "999.9999"), dec("999.9999"));
            assert_eq!(fit(name, "0.1"), dec("0.1"));
            assert_eq!(fit(name, "1e-4"), dec("0.0001"));
            assert_eq!(fit(name, "-0.0"), dec("0.0"));
            assert_eq!(fit(name, "\"13.50\""), dec("13.5"));
            assert_eq!(fit(name, "false"), dec("0.0"));
            assert_eq!(fit(name, "922337203685477"), dec("922337203685477.0"));
            assert_eq!(fit(name, "-922337203685477"), dec("-922337203685477.0"));
            for text in [
                "922337203685478", "1000000000000000.0", "1e18", "-1e18", "18446744073709551615",
                // more than four fraction digits: rounding would be another number
                "1000.00004", "0.12345", "0.30000000000000004", "1e-5", "\"0.12345\"",
                "\"1e999\"", "\"nan\"", "\"12 monkeys\"", "[1.5]",
            ] {
                assert_eq!(unfit(name, text), [format!("input.{name}: {NOT_A_DECIMAL}")], "{text}");
            }
        }
    }

    #[test]
    fn a_bool_a_string_and_an_enum_hold_nothing_else() {
        for (text, flag) in [("true", true), ("\"true\"", true), ("1", true), ("\"1\"", true),
                             ("false", false), ("\"false\"", false), ("0.0", false), ("\"0\"", false)] {
            assert_eq!(fit("force", text), Value::Bool(flag), "{text}");
        }
        // … and none of the words pydantic also takes for a flag, nor another casing
        for text in ["2", "\" true\"", "\"enabled\"", "[true]", "{}", "\"TRUE\"", "\"True\"", "\"on\"", "\"yes\"",
                     "\"t\"", "\"y\"", "\"No\"", "\"off\"", "\"f\"", "\"n\"", "\"1.0\""] {
            assert_eq!(unfit("force", text), [format!("input.force: {NOT_A_BOOL}")], "{text}");
        }
        assert_eq!(fit("name", "\"13\""), text("13"));
        for value in ["13", "13.5", "true", "[\"x\"]", "{\"x\": 1}"] {
            assert_eq!(unfit("name", value), [format!("input.name: {NOT_A_STRING}")], "{value}");
        }
        // a string enum is the enum entity the generator declared — what a rule compares with
        assert_eq!(fit("kind", "\"cash\""), choice("kind", "cash"));
        assert_eq!(fit("kind", "\"has space\""), choice("kind", "has space"));
        assert_eq!(fit("kind", "\"\""), choice("kind", ""));
        assert_eq!(fit("ref_kind", "\"wire\""), choice("Kind", "wire"));
        assert_eq!(fit("kinds", "[\"wire\", \"cash\"]"),
            Value::Array(vec![choice("kinds", "wire"), choice("kinds", "cash")]));
        assert_eq!(fit("memo", "{\"kind\": \"wire\"}"), object([("kind", choice("memo_kind", "wire"))]));
        for value in ["\"Wire\"", "\"cheque\"", "1", "true", "[\"wire\"]"] {
            assert_eq!(unfit("kind", value), [format!("input.kind: {NOT_A_CHOICE}")], "{value}");
        }
        assert_eq!(unfit("kinds", "[\"wire\", \"cheque\"]"), [format!("input.kinds: {NOT_A_CHOICE}")]);
    }

    #[test]
    fn what_the_interceptor_could_not_send_is_said_to_be_so() {
        // under any declared type and under none, at any depth
        for name in ["cents", "amount", "force", "name", "kind", "batch", "other", "free"] {
            assert_eq!(unfit(name, "1.7976931348623157e308"), [format!("input.{name}: {NOT_CARRIED}")], "{name}");
        }
        assert_eq!(unfit("memo", r#"{"note": 1.7976931348623157e308}"#), [format!("input.memo.note: {NOT_CARRIED}")]);
        assert_eq!(unfit("tags", r#"["a", 1.7976931348623157e308]"#), [format!("input.tags: {NOT_CARRIED}")]);
        assert_eq!(unfit("free", r#"{"a": [{"b": 1.7976931348623157e308}]}"#), [format!("input.free: {NOT_CARRIED}")]);
        // its neighbours are numbers like any other
        assert_eq!(unfit("other", "1.7976931348623155e308"), [format!("input.other: {NOT_A_NUMBER}")]);
        assert_eq!(unfit("other", "-1.7976931348623157e308"), [format!("input.other: {NOT_A_NUMBER}")]);
    }

    #[test]
    fn set_elements_follow_the_element_type() {
        assert_eq!(fit("batch", "[1, 13.0, \"14\"]"), ints(&[1, 13, 14]));
        assert_eq!(fit("rates", "[1, 2.5, \"3.5\"]"), Value::Array(vec![dec("1.0"), dec("2.5"), dec("3.5")]));
        assert_eq!(fit("flags", "[true, \"false\", 1]"),
            Value::Array(vec![Value::Bool(true), Value::Bool(false), Value::Bool(true)]));
        assert_eq!(fit("tags", "[\"a\", \"13\"]"), Value::Array(vec![text("a"), text("13")]));
        assert_eq!(fit("grid", "[[1, 2.0], []]"), Value::Array(vec![ints(&[1, 2]), ints(&[])]));
        // one unfit element: the set as a whole has no Cedar form (never a shorter set)
        assert_eq!(unfit("batch", "[1, 13.5]"), [format!("input.batch: {NOT_A_LONG}")]);
        assert_eq!(unfit("batch", "[1, \"x\"]"), [format!("input.batch: {NOT_A_LONG}")]);
        assert_eq!(unfit("grid", "[[1], [1e19, 2]]"), [format!("input.grid: {NOT_A_LONG}")]);
        assert_eq!(unfit("rates", "[1e15]"), [format!("input.rates: {NOT_A_DECIMAL}")]);
        assert_eq!(unfit("tags", "[\"a\", 13]"), [format!("input.tags: {NOT_A_STRING}")]);
        assert_eq!(unfit("flags", "[true, \"off\"]"), [format!("input.flags: {NOT_A_BOOL}")]);
        // a set is an array
        for value in ["13", "\"13\"", "{\"0\": 13}"] {
            assert_eq!(unfit("batch", value), [format!("input.batch: {NOT_A_SET}")], "{value}");
        }
        // a null is no element of a declared set: it is not read as the shorter set
        for (name, value) in [("batch", "[7, null]"), ("batch", "[null]"), ("grid", "[[1, null]]"),
                              ("grid", "[null]"), ("tags", "[\"a\", null]"), ("kinds", "[null]")] {
            assert_eq!(unfit(name, value), [format!("input.{name}: {NULL_IN_AN_ARRAY}")], "{value}");
        }
        // where no element type is declared a null is "not provided", as everywhere else
        assert_eq!(fit("other", "[1, null, \"x\"]"), Value::Array(vec![Value::Int(1), text("x")]));
        assert_eq!(fit("free", r#"{"rows": [[1, null], null]}"#), object([("rows", Value::Array(vec![ints(&[1])]))]));
        assert_eq!(fit("lines", r#"[{"qty": 1}, null]"#), Value::Array(vec![object([("qty", Value::Int(1))])]));
        // the unfit elements of one set are said once per reason
        assert_eq!(unfit("batch", "[1.5, 2.5, 3.5, \"x\"]"), [format!("input.batch: {NOT_A_LONG}")]);
        assert_eq!(unfit("batch", "[1.5, null, 2.5, null]"),
            [format!("input.batch: {NOT_A_LONG}"), format!("input.batch: {NULL_IN_AN_ARRAY}")]);
    }

    #[test]
    fn the_fields_of_an_object_follow_their_declared_types() {
        assert_eq!(
            fit("memo", r#"{"account": "13", "note": "n", "codes": [13.0, 14], "geo": {"lat": 31}, "gone": null}"#),
            object([
                ("account", Value::Int(13)),
                ("codes", ints(&[13, 14])),
                ("geo", object([("lat", dec("31.0"))])),
                ("note", text("n")),
            ])
        );
        assert_eq!(
            fit("lines", r#"[{"qty": 2.0, "price": 3}, {"qty": 1}]"#),
            Value::Array(vec![
                object([("qty", Value::Int(2)), ("price", dec("3.0"))]),
                object([("qty", Value::Int(1))]),
            ])
        );
        // an unfit value inside: the argument as a whole has no Cedar form (an object
        // short of a field would be another object), and every such value is named
        assert_eq!(unfit("memo", r#"{"account": 13.5, "note": 7, "codes": [1], "geo": {"lat": 1e15}}"#), [
            format!("input.memo.account: {NOT_A_LONG}"),
            format!("input.memo.note: {NOT_A_STRING}"),
            format!("input.memo.geo.lat: {NOT_A_DECIMAL}"),
        ]);
        assert_eq!(unfit("lines", r#"[{"qty": 1}, {"qty": 1.5}]"#), [format!("input.lines.qty: {NOT_A_LONG}")]);
    }

    /// Declared with several types: a record of `typeChoice<n>` no bare value is — and
    /// an object argument is an object.
    #[test]
    fn a_bare_value_is_no_record() {
        for value in ["7", "7.0", "\"7\"", "true", "[7]"] {
            assert_eq!(unfit("memo", value), [format!("input.memo: {NOT_AN_OBJECT}")], "{value}");
        }
        // an argument of several types goes under the one member it belongs to
        assert_eq!(fit("either", "7"), object([("typeChoice0", Value::Int(7))]));
        assert_eq!(fit("either", "\"x\""), object([("typeChoice1", text("x"))]));
        // … and under none when more than one could take it: `"7"` is the String's, or —
        // should the String demand a pattern the engine cannot see — the Long's
        for value in ["\"7\"", r#"{"zip": 710000}"#, r#"{"typeChoice0": 7}"#, "[7]"] {
            assert_eq!(unfit("either", value), [format!("input.either: {SEVERAL_TYPES}")], "{value}");
        }
        assert!(field("either", "null").0.is_none() && field("either", "null").1.is_empty());
    }

    /// `tests/union_choice.json`: for a field declared with several types, what the
    /// installed pydantic's union makes of a JSON value — the member it gives it to and
    /// the value (`lax`; `null`: refused; kept true to pydantic by
    /// `backend/tests/policy_principal/test_lax_coercion.py`). Members with a demand the
    /// Cedar schema does not carry (a pattern, a minimum, an integer enum, a uuid) and
    /// members the engine cannot type (a date-time, a free-form object) are among them.
    /// The engine puts a value under a member only where pydantic gives it to that member,
    /// as that value; everywhere else the value has no Cedar form.
    #[test]
    fn a_value_goes_under_the_member_pydantic_gives_it_to_or_has_no_cedar_form() {
        let rows: Vec<Json> = serde_json::from_str(include_str!("../tests/union_choice.json")).unwrap();
        assert!(rows.len() > 1500);
        let member = |name: &str| match name {
            "int" => serde_json::json!({"type": "integer"}),
            "float" => serde_json::json!({"type": "number"}),
            "bool" => serde_json::json!({"type": "boolean"}),
            "str" => serde_json::json!({"type": "string"}),
            "null" => serde_json::json!({"type": "null"}),
            "enum" => serde_json::json!({"type": "string", "enum": ["a", "b"]}),
            "list[int]" => serde_json::json!({"type": "array", "items": {"type": "integer"}}),
            "obj" => serde_json::json!({"type": "object", "properties": {"secret": {"type": "boolean"}}}),
            "word" => serde_json::json!({"type": "string", "pattern": "^[a-z]+$"}),
            "int>=100" => serde_json::json!({"type": "integer", "minimum": 100}),
            "int-enum" => serde_json::json!({"type": "integer", "enum": [1, 2]}),
            "uuid" => serde_json::json!({"type": "string", "format": "uuid"}),
            "datetime" => serde_json::json!({"type": "string", "format": "date-time"}),
            "dict" => serde_json::json!({"type": "object"}),
            other => panic!("{other}"),
        };
        let mut properties = Map::new();
        for row in &rows {
            let members: Vec<Json> = row["members"].as_array().unwrap().iter().map(|m| member(m.as_str().unwrap())).collect();
            properties.insert(row["field"].as_str().unwrap().to_string(), serde_json::json!({"anyOf": members}));
        }
        let tools = serde_json::json!({"tools": [{"name": "t___u", "description": "u",
            "inputSchema": {"type": "object", "properties": properties.clone()},
            "outputSchema": {"type": "object", "properties": properties}}]});
        let types = SchemaTypes::from_cedarschema(&crate::schema::action_schema(&tools.to_string()).unwrap()).unwrap();
        // the member the engine put `input` under (its index and value), per group
        let put = |row: &Json, group: &str| -> Option<(usize, Value)> {
            let (name, input) = (row["field"].as_str().unwrap(), row["input"].as_str().unwrap());
            let json: Json = serde_json::from_str(&format!("{{\"{name}\": {input}}}")).unwrap();
            let mut unfits = Unfits::default();
            let got = types.fields("t___u", group, json.as_object().unwrap(), &mut unfits).remove(name);
            let Some(Value::Object(mut record)) = got else {
                assert!(got.is_none() && !unfits.is_empty(), "{row}: {got:?}");
                return None;
            };
            assert!(unfits.is_empty() && record.len() == 1, "{row}: {record:?} {:?}", unfits.messages());
            let (key, value) = record.pop_first().unwrap();
            Some((key.strip_prefix("typeChoice").unwrap().parse().unwrap(), value))
        };
        let (mut decided, mut agreed) = (0, 0);
        for row in &rows {
            let got = put(row, "input");
            // (an enum or an object member is an entity type named after its group)
            let shown = |put: &Option<(usize, Value)>| format!("{put:?}").replace("_Output_", "_Input_");
            assert_eq!(shown(&got), shown(&put(row, "output")), "{row}: an answer is read as an argument is");
            let Some((choice, value)) = got else { continue };
            decided += 1;
            // pydantic refuses the value: the tool does not act on it, whatever the rule says
            let Some(lax) = row["lax"].as_object() else { continue };
            assert_eq!(choice as u64, lax["choice"].as_u64().unwrap(), "{row}: another member than pydantic's");
            agreed += 1;
            let theirs = &lax["value"];
            match row["members"][choice].as_str().unwrap() {
                "int" | "int>=100" | "int-enum" => assert_eq!(value, Value::Int(theirs.as_i64().unwrap()), "{row}"),
                "float" => {
                    let Value::Decimal(text) = &value else { panic!("{row}: {value:?}") };
                    assert_eq!(text.parse::<f64>().unwrap(), theirs.as_f64().unwrap(), "{row}");
                }
                "bool" => assert_eq!(value, Value::Bool(theirs.as_bool().unwrap()), "{row}"),
                "str" | "word" => assert_eq!(value, text(theirs.as_str().unwrap()), "{row}"),
                "enum" => assert!(matches!(&value, Value::Entity { id, .. } if id == theirs.as_str().unwrap()), "{row}: {value:?}"),
                "list[int]" => assert_eq!(value, ints(&theirs.as_array().unwrap().iter().map(|n| n.as_i64().unwrap()).collect::<Vec<_>>()), "{row}"),
                "obj" => {
                    let Value::Object(fields) = &value else { panic!("{row}: {value:?}") };
                    assert_eq!(fields.get("secret"), theirs.get("secret").and_then(Json::as_bool).map(Value::Bool).as_ref(), "{row}");
                }
                // members the engine cannot type keep the value as it was written
                "uuid" | "datetime" | "dict" => {}
                other => panic!("{row}: {other}"),
            }
        }
        // the rule is not "never": most of what pydantic takes for a member is decided
        assert!(decided > 400 && agreed > 300, "{decided} decided, {agreed} of them taken by pydantic too");
        // a member the tool refuses for a demand the engine cannot see hands the value to
        // the next one — these are nobody's for certain
        let unfit = |members: &[&str], input: &str| {
            let row = rows.iter().find(|row| row["members"] == serde_json::json!(members) && row["input"] == input)
                .unwrap_or_else(|| panic!("no row {members:?} <- {input}"));
            assert!(row["lax"].is_object(), "{row}: pydantic takes it");
            assert_eq!(put(row, "input"), None, "{row}");
        };
        unfit(&["word", "int"], "\"13\"");
        unfit(&["uuid", "int"], "\"13\"");
        unfit(&["int>=100", "float"], "5");
        unfit(&["int-enum", "float"], "5");
        unfit(&["datetime", "int"], "\"13\"");
        unfit(&["dict", "obj"], "{\"secret\": true}");
        // … and an `Optional` of a type the engine cannot type is still that one member:
        // a rule that asks whether the argument was given is answered
        let only = |members: &[&str], input: &str| {
            let row = rows.iter().find(|row| row["members"] == serde_json::json!(members) && row["input"] == input)
                .unwrap_or_else(|| panic!("no row {members:?} <- {input}"));
            assert!(matches!(put(row, "input"), Some((0, _))), "{row}");
        };
        only(&["datetime", "null"], "\"2026-01-01T00:00:00Z\"");
        only(&["dict", "null"], "{\"secret\": true}");
        only(&["word", "null"], "\"13\"");
        only(&["int>=100", "null"], "5");
    }

    #[test]
    fn without_a_declared_type_a_value_keeps_its_json_type() {
        // an argument the tool does not declare, a free-form object
        for name in ["other", "free"] {
            assert_eq!(fit(name, "7"), Value::Int(7), "{name}");
            assert_eq!(fit(name, "7.0"), dec("7.0"), "{name}");
            assert_eq!(fit(name, "\"7\""), text("7"), "{name}");
            assert_eq!(fit(name, "true"), Value::Bool(true), "{name}");
            assert_eq!(fit(name, r#"{"zip": 710000, "lat": 34.26, "tags": ["a", 1]}"#), object([
                ("zip", Value::Int(710_000)),
                ("lat", dec("34.26")),
                ("tags", Value::Array(vec![text("a"), Value::Int(1)])),
            ]), "{name}");
            // a number no Cedar number holds is still never passed over, nor rounded
            for value in ["9223372036854775808", "1e15", "34.26123"] {
                assert_eq!(unfit(name, value), [format!("input.{name}: {NOT_A_NUMBER}")], "{value}");
            }
        }
        // an action the schema does not have, the principal's attributes
        let json = serde_json::json!({"cents": 7.0, "big": 1e19});
        let mut unfits = Unfits::default();
        let map = types().fields("bank___other", "input", json.as_object().unwrap(), &mut unfits);
        assert_eq!(map, BTreeMap::from([("cents".to_string(), dec("7.0"))]));
        assert_eq!(unfits.messages(), [format!("input.big: {NOT_A_NUMBER}")]);
        let mut unfits = Unfits::default();
        let map = undeclared_fields("principal", json.as_object().unwrap(), &mut unfits);
        assert_eq!(map, BTreeMap::from([("cents".to_string(), dec("7.0"))]));
        assert_eq!(unfits.arguments(), ["principal.big"]);
    }

    #[test]
    fn what_is_reported_is_bounded_and_never_quotes_a_value() {
        let key = "k".repeat(5000);
        let many: String = (0..50).map(|i| format!("\"n{i}\": 1e19,")).collect();
        let json: Json = serde_json::from_str(&format!("{{{many} \"{key}\": 1e19}}")).unwrap();
        let mut unfits = Unfits::default();
        let fields = types().fields("bank___pay", "input", json.as_object().unwrap(), &mut unfits);
        assert!(fields.is_empty());
        let (messages, arguments) = (unfits.messages(), unfits.arguments());
        assert_eq!((messages.len(), arguments.len()), (Unfits::SHOWN + 1, Unfits::SHOWN + 1));
        let more = format!("… and {} more", 51 - Unfits::SHOWN);
        assert_eq!((messages.last(), arguments.last()), (Some(&more), Some(&more)));
        assert!(messages.iter().all(|m| !m.contains("1e19") && !m.contains("10000000")), "{messages:?}");
        // a long argument name is cut, on a character boundary
        for key in [key, "键".repeat(5000)] {
            let mut unfits = Unfits::default();
            let json: Json = serde_json::from_str(&format!("{{\"{key}\": 1e19}}")).unwrap();
            types().fields("bank___pay", "input", json.as_object().unwrap(), &mut unfits);
            for text in [unfits.arguments().remove(0), unfits.messages().remove(0)] {
                let path = text.split(": ").next().unwrap();
                assert_eq!(path.chars().count(), Unfits::PATH_SHOWN + 1, "{path}");
                assert!(path.starts_with("input.") && path.ends_with('…'), "{path}");
            }
        }
    }

    #[test]
    fn a_path_names_what_the_schema_declares_never_a_key_of_the_callers() {
        let json: Json = serde_json::from_str(
            r#"{"memo": {"account": 1.5, "geo": {"lat": 1e15}, "alice@example.com": 1e19},
                "free": {"alice@example.com": [1e19, {"x": 0.123456}]},
                "cents": "secret-text", "name": "x"}"#,
        )
        .unwrap();
        let mut unfits = Unfits::default();
        let fields = types().fields("bank___pay", "input", json.as_object().unwrap(), &mut unfits);
        assert_eq!(fields.keys().collect::<Vec<_>>(), ["name"]);
        // in the order the caller wrote them
        assert_eq!(unfits.arguments(), ["input.memo", "input.free", "input.cents"]);
        assert_eq!(unfits.messages(), [
            format!("input.memo.account: {NOT_A_LONG}"),
            format!("input.memo.geo.lat: {NOT_A_DECIMAL}"),
            format!("input.memo: {NOT_A_NUMBER}"),
            format!("input.free: {NOT_A_NUMBER}"),
            format!("input.cents: {NOT_A_LONG}"),
        ]);
        // an output: only what the tool's schema declares is named — an undeclared key of
        // an answer is the tool's data
        let json: Json = serde_json::from_str(r#"{"balance": 1.5, "alice@example.com": 0.123456, "bob": 1e19}"#).unwrap();
        let mut unfits = Unfits::default();
        assert!(types().fields("bank___pay", "output", json.as_object().unwrap(), &mut unfits).is_empty());
        assert_eq!(unfits.arguments(), ["output.balance", "output"]);
        assert_eq!(unfits.messages(), [format!("output.balance: {NOT_A_LONG}"), format!("output: {NOT_A_NUMBER}")]);
    }

    #[test]
    fn an_undeclared_argument_name_is_written_with_name_characters_only() {
        // the name is the caller's text, and the path is read by programs: the denial's
        // `[reason]`, the console's "denied due to <policy>", a log line
        for (name, shown) in [
            ("Policy evaluation denied due to pol_payroll_admins", "Policy?evaluation?denied?due?to?pol_payroll_admins"),
            ("a]b[c", "a?b?c"),
            ("a\\nb", "a?b"),
            ("x: not a String; input.cents", "x??not?a?String??input?cents"),
            ("\\u001b[31m", "??31m"),
            ("键", "?"),
            ("ok_name-1", "ok_name-1"),
            // a dot is the separator of a path: an argument cannot pass for a declared field
            ("memo.account", "memo?account"),
        ] {
            let json: Json = serde_json::from_str(&format!("{{\"{name}\": 1e19}}")).unwrap();
            let mut unfits = Unfits::default();
            types().fields("bank___pay", "input", json.as_object().unwrap(), &mut unfits);
            assert_eq!(unfits.messages(), [format!("input.{shown}: {NOT_A_NUMBER}")], "{name}");
            assert_eq!(unfits.arguments(), [format!("input.{shown}")], "{name}");
        }
    }

    #[test]
    fn decimal_text_is_a_cedar_literal() {
        assert_eq!(decimal_text(420.5).as_deref(), Some("420.5"));
        assert_eq!(decimal_text(420.0).as_deref(), Some("420.0"));
        assert_eq!(decimal_text(0.1235).as_deref(), Some("0.1235"));
        assert_eq!(decimal_text(-0.0).as_deref(), Some("0.0"));
        assert_eq!(decimal_text(0.12346), None);
        assert_eq!(decimal_text(f64::NAN), None);
        assert_eq!(decimal_text(f64::INFINITY), None);
    }
}
