//! The new task prompt's backend, model and effort: what each offers, and the golem arguments
//! that set them.

use std::collections::HashMap;
use std::path::Path;

use serde::Deserialize;
use serde_json::Value;

use crate::alias::Expansion;
use crate::board;
use crate::golem_cli;
use crate::ledger::{
    self, BACKEND_CLAUDE, BACKEND_CODEX, BACKEND_T3, DEFAULT_T3_PROVIDER, PROVIDER_ANTIGRAVITY,
    Tasks,
};

pub const BACKENDS: [&str; 3] = [BACKEND_CLAUDE, BACKEND_CODEX, BACKEND_T3];
/// What fits on the model row beside the button for the full list.
const SUGGESTED_MODEL_LIMIT: usize = 3;
const MODEL_BRANDS: [&str; 3] = ["Claude ", "GPT-", "Gemini "];
const SHORT_MODEL_ARGUMENT: &str = "-m";
const EFFORT_ARGUMENT: &str = "--effort";
const CONFIG_ARGUMENT: &str = "--config";
const SHORT_CONFIG_ARGUMENT: &str = "-c";
const CODEX_MODEL_KEY: &str = "model";
const CODEX_EFFORT_KEY: &str = "model_reasoning_effort";

struct Provider {
    name: &'static str,
    /// T3 Code's name for it, which also names its model cache.
    driver: &'static str,
    /// The T3 Code option that holds a model's effort levels.
    effort_option_id: &'static str,
}

const PROVIDERS: [Provider; 3] = [
    Provider {
        name: BACKEND_CLAUDE,
        driver: "claudeAgent",
        effort_option_id: "effort",
    },
    Provider {
        name: BACKEND_CODEX,
        driver: "codex",
        effort_option_id: "reasoningEffort",
    },
    Provider {
        name: PROVIDER_ANTIGRAVITY,
        driver: "antigravity",
        effort_option_id: "thinking_level",
    },
];

/// A provider and its model's slug, since two providers can offer the same slug.
pub type ModelId = (&'static str, String);

pub struct Model {
    pub provider: &'static str,
    pub slug: String,
    pub name: String,
    aliases: Vec<String>,
    is_default: bool,
    effort_levels: Vec<EffortLevel>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct EffortLevel {
    pub id: String,
    pub label: String,
    #[serde(default)]
    is_default: bool,
}

#[derive(Default, Deserialize)]
#[serde(default)]
struct ModelCache {
    models: Vec<Value>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct CachedModel {
    slug: String,
    name: String,
    #[serde(default)]
    aliases: Vec<String>,
    #[serde(default)]
    is_default: bool,
    capabilities: Option<Capabilities>,
}

#[derive(Default, Deserialize)]
#[serde(default, rename_all = "camelCase")]
struct Capabilities {
    option_descriptors: Vec<OptionDescriptor>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct OptionDescriptor {
    id: String,
    #[serde(default)]
    options: Vec<EffortLevel>,
    current_value: Option<Value>,
    /// Levels that only work as a keyword in the prompt, such as Ultrathink.
    #[serde(default)]
    prompt_injected_values: Vec<String>,
}

fn parse_models(provider: &Provider, text: &str) -> Vec<Model> {
    let cache: ModelCache = serde_json::from_str(text).unwrap_or_default();
    (cache.models.into_iter())
        .filter_map(|model| serde_json::from_value::<CachedModel>(model).ok())
        .map(|model| {
            let descriptors = model.capabilities.unwrap_or_default().option_descriptors;
            let effort_option =
                (descriptors.into_iter()).find(|option| option.id == provider.effort_option_id);
            let effort_levels = effort_option.map_or(Vec::new(), |option| {
                let mut levels = option.options;
                levels.retain(|level| !option.prompt_injected_values.contains(&level.id));
                // Antigravity's models give their default only as the current value.
                if !levels.iter().any(|level| level.is_default) {
                    let current = option.current_value.as_ref().and_then(Value::as_str);
                    for level in &mut levels {
                        level.is_default = current == Some(&level.id);
                    }
                }
                levels
            });
            Model {
                provider: provider.name,
                slug: model.slug,
                name: model.name,
                aliases: model.aliases,
                is_default: model.is_default,
                effort_levels,
            }
        })
        .collect()
}

impl Model {
    pub fn id(&self) -> ModelId {
        (self.provider, self.slug.clone())
    }

    /// Whether the name is this model's, ignoring a context size such as `opus[1m]`.
    fn is_named(&self, name: &str) -> bool {
        let name = name.split('[').next().unwrap_or(name);
        self.slug == name || self.aliases.iter().any(|alias| alias == name)
    }

    /// The name without its brand, to fit more models on a row.
    pub fn short_name(&self) -> &str {
        (MODEL_BRANDS.iter())
            .find_map(|brand| self.name.strip_prefix(brand))
            .unwrap_or(&self.name)
    }

    /// Whether both are versions of one model, such as Opus. Only their names tell.
    fn is_same_type(&self, other: &Model) -> bool {
        let words = |model: &Model| -> Vec<String> {
            (model.name.split([' ', '-']))
                .filter(|word| !word.starts_with(|first: char| first.is_ascii_digit()))
                .map(str::to_string)
                .collect()
        };
        self.provider == other.provider && words(self) == words(other)
    }
}

/// The model and effort set up for a backend's tasks on a provider.
struct Defaults {
    backend: &'static str,
    provider: &'static str,
    model: Option<String>,
    effort: Option<String>,
    /// Efforts set for one model, by its slug.
    model_efforts: HashMap<String, String>,
}

fn string(value: &Value) -> Option<String> {
    value.as_str().map(str::to_string)
}

fn claude_defaults(settings: &Value) -> Defaults {
    let effort = |settings: &Value| string(&settings["effortLevel"]);
    let model_settings = settings["modelSettings"].as_object().into_iter().flatten();
    Defaults {
        backend: BACKEND_CLAUDE,
        provider: BACKEND_CLAUDE,
        model: string(&settings["model"]),
        effort: effort(settings),
        model_efforts: model_settings
            .filter_map(|(slug, settings)| Some((slug.clone(), effort(settings)?)))
            .collect(),
    }
}

fn codex_defaults(config: &toml::Table) -> Defaults {
    let setting = |key| config.get(key)?.as_str().map(str::to_string);
    Defaults {
        backend: BACKEND_CODEX,
        provider: BACKEND_CODEX,
        model: setting(CODEX_MODEL_KEY),
        effort: setting(CODEX_EFFORT_KEY),
        model_efforts: HashMap::new(),
    }
}

/// The provider of one of T3 Code's provider instances, such as an added Claude account.
fn instance_provider(settings: &Value, instance_id: &str) -> Option<&'static Provider> {
    let driver = &settings["providerInstances"][instance_id]["driver"];
    let driver = driver.as_str().unwrap_or(instance_id);
    PROVIDERS.iter().find(|provider| provider.driver == driver)
}

/// golem applies T3 Code's default effort only to its default model.
fn t3_defaults(settings: &Value) -> Option<Defaults> {
    let selection = &settings["defaultModelSelection"];
    let provider = instance_provider(settings, selection["instanceId"].as_str()?)?;
    let model = string(&selection["model"])?;
    let mut options = selection["options"].as_array().into_iter().flatten();
    let effort = options
        .find(|option| option["id"] == provider.effort_option_id)
        .and_then(|option| string(&option["value"]));
    Some(Defaults {
        backend: BACKEND_T3,
        provider: provider.name,
        model: Some(model.clone()),
        effort: None,
        model_efforts: effort.map(|effort| (model, effort)).into_iter().collect(),
    })
}

/// The models T3 Code lists, and what decides which of them to suggest.
#[derive(Default)]
pub struct ModelCatalog {
    /// Empty when T3 Code isn't installed.
    models: Vec<Model>,
    defaults: Vec<Defaults>,
    /// The providers and names of the models tasks ran on, latest first.
    recent: Vec<(String, String)>,
    /// The providers and names of the models starred in T3 Code.
    starred: Vec<(String, String)>,
}

fn read_json(path: &Path) -> Value {
    let text = std::fs::read_to_string(path).unwrap_or_default();
    serde_json::from_str(&text).unwrap_or_default()
}

fn recent_models(tasks: &Tasks) -> Vec<(String, String)> {
    let mut tasks: Vec<_> = (tasks.values())
        .filter_map(|task| {
            let model = board::task_model(task)?;
            Some((
                task.started_at.as_deref()?,
                board::task_provider(task),
                model,
            ))
        })
        .collect();
    tasks.sort_by_key(|(started_at, ..)| std::cmp::Reverse(*started_at));
    (tasks.into_iter())
        .map(|(_, provider, model)| (provider.to_string(), model.to_string()))
        .collect()
}

fn starred_models(t3_settings: &Value) -> Vec<(String, String)> {
    let favorites = t3_settings["favorites"].as_array().into_iter().flatten();
    favorites
        .filter_map(|favorite| {
            let provider = instance_provider(t3_settings, favorite["provider"].as_str()?)?;
            Some((provider.name.to_string(), string(&favorite["model"])?))
        })
        .collect()
}

impl ModelCatalog {
    pub fn load(tasks: &Tasks) -> ModelCatalog {
        let t3_home = golem_cli::t3_home();
        let t3_settings = read_json(&t3_home.join("userdata").join("settings.json"));
        let claude_settings = ledger::home_directory()
            .join(".claude")
            .join("settings.json");
        let codex_config = std::fs::read_to_string(golem_cli::codex_home().join("config.toml"));
        let codex_config = codex_config.unwrap_or_default().parse().unwrap_or_default();
        ModelCatalog {
            models: (PROVIDERS.iter())
                .flat_map(|provider| {
                    let file_name = format!("{}.json", provider.driver);
                    let path = t3_home.join("caches").join(file_name);
                    parse_models(provider, &std::fs::read_to_string(path).unwrap_or_default())
                })
                .collect(),
            defaults: [
                claude_defaults(&read_json(&claude_settings)),
                codex_defaults(&codex_config),
            ]
            .into_iter()
            .chain(t3_defaults(&t3_settings))
            .collect(),
            recent: recent_models(tasks),
            starred: starred_models(&t3_settings),
        }
    }

    fn defaults(&self, backend: &str, provider: &str) -> Option<&Defaults> {
        (self.defaults.iter())
            .find(|defaults| defaults.backend == backend && defaults.provider == provider)
    }

    fn default_model(&self, backend: &str, provider: &str) -> Option<&Model> {
        let name = (self.defaults(backend, provider)).and_then(|defaults| defaults.model.as_ref());
        (self.models.iter())
            .filter(|model| model.provider == provider)
            .find(|model| name.map_or(model.is_default, |name| model.is_named(name)))
    }

    fn default_effort<'a>(&self, backend: &str, model: &'a Model) -> Option<&'a EffortLevel> {
        let effort = (self.defaults(backend, model.provider)).and_then(|defaults| {
            (defaults.model_efforts.get(&model.slug)).or(defaults.effort.as_ref())
        });
        let mut levels = model.effort_levels.iter();
        (levels.clone())
            .find(|level| Some(&level.id) == effort)
            .or_else(|| levels.find(|level| level.is_default))
    }

    /// The models to list before a search: the default, then the latest of each type, with
    /// recently used and starred types first. A picked model that isn't one of them comes last.
    fn listed_models<'a>(
        &'a self,
        offered: &[&'a Model],
        default: Option<&'a Model>,
        picked: Option<&'a Model>,
    ) -> Vec<&'a Model> {
        // T3 Code lists the versions of a model newest first.
        let latest_of = |model: &Model| offered.iter().copied().find(|m| m.is_same_type(model));
        let preferred = (self.recent.iter().chain(&self.starred)).filter_map(|(provider, name)| {
            let is_model = |model: &&Model| model.provider == provider && model.is_named(name);
            offered.iter().copied().find(is_model)
        });
        let latest = (preferred.chain(offered.iter().copied())).filter_map(latest_of);
        let mut listed: Vec<&Model> = Vec::new();
        for model in default.into_iter().chain(latest).chain(picked) {
            if !listed.iter().any(|other| other.id() == model.id()) {
                listed.push(model);
            }
        }
        listed
    }
}

/// The listed models that fit on the row, with a picked one that doesn't fit in the last spot.
fn suggested_models<'a>(listed: &[&'a Model], picked: Option<&'a Model>) -> Vec<&'a Model> {
    let mut suggested: Vec<&Model> = listed.iter().copied().take(SUGGESTED_MODEL_LIMIT).collect();
    if let Some(picked) = picked
        && !suggested.iter().any(|model| model.id() == picked.id())
    {
        suggested.pop();
        suggested.push(picked);
    }
    suggested
}

/// What was picked in the controls; `None` leaves the backend's default.
#[derive(Default)]
pub struct AgentPicks {
    pub backend: Option<String>,
    pub model: Option<ModelId>,
    pub effort: Option<String>,
}

pub struct AgentControls<'a> {
    pub backend: String,
    pub is_backend_locked: bool,
    pub models: Vec<&'a Model>,
    /// The models to list before a search.
    pub listed_models: Vec<&'a Model>,
    pub suggested_models: Vec<&'a Model>,
    /// The locked, picked or default model, when it's one of T3 Code's.
    pub model: Option<&'a Model>,
    /// The model the alias sets, as it's written there.
    pub locked_model: Option<String>,
    pub picked_model: Option<&'a Model>,
    pub effort_levels: Vec<&'a EffortLevel>,
    /// The locked, picked or default effort.
    pub effort: Option<&'a EffortLevel>,
    pub locked_effort: Option<String>,
    pub picked_effort: Option<&'a EffortLevel>,
    is_provider_locked: bool,
    /// An argument the alias passes that the backend's CLI lacks or reads differently.
    pub unsupported_argument: Option<&'static str>,
}

/// The last value codex's `-c key=value` arguments give the key.
fn codex_config_value(arguments: &[String], key: &str) -> Option<String> {
    let mut value = None;
    let mut words = arguments.iter();
    while let Some(word) = words.next() {
        let assignment = if word == SHORT_CONFIG_ARGUMENT || word == CONFIG_ARGUMENT {
            words.next().map(String::as_str)
        } else {
            (word.strip_prefix(CONFIG_ARGUMENT)).and_then(|rest| rest.strip_prefix('='))
        };
        if let Some((name, text)) = assignment.and_then(|assignment| assignment.split_once('='))
            && name.trim() == key
        {
            value = Some(text.trim().trim_matches(['"', '\'']).to_string());
        }
    }
    value
}

impl<'a> AgentControls<'a> {
    pub fn new(
        picks: &AgentPicks,
        default_backend: &str,
        expansion: &Expansion,
        catalog: &'a ModelCatalog,
    ) -> AgentControls<'a> {
        let backend = (expansion.backend.as_ref())
            .or(picks.backend.as_ref())
            .map_or(default_backend, String::as_str);
        let is_t3 = backend == BACKEND_T3;
        let argument = |name| {
            board::agent_argument_value(&expansion.agent_arguments, name).map(str::to_string)
        };
        let codex_config = |key| codex_config_value(&expansion.agent_arguments, key);
        let locked_provider = argument(board::PROVIDER_ARGUMENT).filter(|_| is_t3);
        let locked_model = argument(board::MODEL_ARGUMENT)
            .or_else(|| argument(SHORT_MODEL_ARGUMENT))
            .or_else(|| codex_config(CODEX_MODEL_KEY));
        let locked_effort = argument(EFFORT_ARGUMENT).or_else(|| codex_config(CODEX_EFFORT_KEY));

        // The provider of a model that isn't picked from the list.
        let default_provider = match &locked_provider {
            Some(provider) => provider.as_str(),
            None if is_t3 => DEFAULT_T3_PROVIDER,
            None => backend,
        };
        let is_any_provider = is_t3 && locked_provider.is_none();
        let models: Vec<&Model> = (catalog.models.iter())
            .filter(|model| is_any_provider || model.provider == default_provider)
            .collect();
        let default_model = catalog.default_model(backend, default_provider);
        let picked_model = (models.iter().copied())
            .find(|model| locked_model.is_none() && picks.model == Some(model.id()));
        let model = match &locked_model {
            Some(name) => (models.iter().copied())
                .find(|model| model.provider == default_provider && model.is_named(name)),
            None => picked_model.or(default_model),
        };
        let effort_levels: Vec<&EffortLevel> =
            (model.into_iter().flat_map(|model| &model.effort_levels)).collect();
        let level = |id: &String| effort_levels.iter().copied().find(|level| level.id == *id);
        let picked_effort = (picks.effort.as_ref())
            .filter(|_| locked_effort.is_none())
            .and_then(level);
        let effort = match &locked_effort {
            Some(id) => level(id),
            None => picked_effort
                .or_else(|| model.and_then(|model| catalog.default_effort(backend, model))),
        };

        let listed_models = catalog.listed_models(&models, default_model, picked_model);

        // golem checks a t3 task's arguments itself.
        let foreign_arguments: &[&'static str] = match backend {
            BACKEND_CLAUDE => &[
                board::PROVIDER_ARGUMENT,
                SHORT_MODEL_ARGUMENT,
                SHORT_CONFIG_ARGUMENT,
                CONFIG_ARGUMENT,
            ],
            BACKEND_CODEX => &[board::PROVIDER_ARGUMENT, EFFORT_ARGUMENT],
            _ => &[],
        };
        AgentControls {
            backend: backend.to_string(),
            is_backend_locked: expansion.backend.is_some(),
            suggested_models: suggested_models(&listed_models, picked_model),
            listed_models,
            models,
            model,
            locked_model,
            picked_model,
            effort_levels,
            effort,
            locked_effort,
            picked_effort,
            is_provider_locked: locked_provider.is_some(),
            unsupported_argument: (foreign_arguments.iter().copied())
                .find(|name| argument(name).is_some()),
        }
    }

    /// The model's short name, with its provider when another provider offers the same model.
    pub fn model_label(&self, model: &Model) -> String {
        let is_shared = (self.models.iter()).any(|other| {
            other.provider != model.provider
                && (other.slug == model.slug || other.name == model.name)
        });
        if is_shared {
            format!("{} ({})", model.short_name(), model.provider)
        } else {
            model.short_name().to_string()
        }
    }

    /// The backend's own arguments for the picked model and effort. Claude's defaults are passed
    /// too, because its CLI can resolve the same settings to another model or effort.
    pub fn agent_arguments(&self) -> Vec<String> {
        let is_claude = self.backend == BACKEND_CLAUDE;
        let default_model = (self.model).filter(|_| is_claude && self.locked_model.is_none());
        let default_effort = (self.effort).filter(|_| is_claude && self.locked_effort.is_none());
        let mut arguments = Vec::new();
        if let Some(model) = self.picked_model.or(default_model) {
            if self.backend == BACKEND_T3 && !self.is_provider_locked {
                arguments.extend([board::PROVIDER_ARGUMENT.to_string(), model.provider.into()]);
            }
            arguments.extend([board::MODEL_ARGUMENT.to_string(), model.slug.clone()]);
        }
        if let Some(effort) = self.picked_effort.or(default_effort) {
            arguments.extend(if self.backend == BACKEND_CODEX {
                let assignment = format!("{CODEX_EFFORT_KEY}={}", effort.id);
                [SHORT_CONFIG_ARGUMENT.to_string(), assignment]
            } else {
                [EFFORT_ARGUMENT.to_string(), effort.id.clone()]
            });
        }
        arguments
    }
}

#[cfg(test)]
pub mod tests {
    use super::*;
    use crate::ledger::Task;

    const CLAUDE_CACHE: &str = r#"{"models": [
        {"slug": "claude-opus-5-6", "name": "Claude Opus 5.6", "aliases": ["opus"],
         "isDefault": true, "capabilities": {"optionDescriptors": [{"id": "effort",
            "promptInjectedValues": ["ultrathink"], "options": [
                {"id": "medium", "label": "Medium", "isDefault": true},
                {"id": "high", "label": "High"}, {"id": "ultrathink", "label": "Ultrathink"}]}]}},
        {"slug": "claude-opus-5-5", "name": "Claude Opus 5.5", "capabilities": {
            "optionDescriptors": [{"id": "effort", "options": [
                {"id": "medium", "label": "Medium", "isDefault": true},
                {"id": "high", "label": "High"}]}]}},
        {"slug": "claude-fable-5", "name": "Claude Fable 5"},
        {"slug": "claude-haiku-4-5", "name": "Claude Haiku 4.5", "capabilities": {
            "optionDescriptors": [{"id": "thinking", "type": "boolean", "label": "Thinking"}]}},
        {"name": "No slug"}
    ]}"#;
    const CODEX_CACHE: &str = r#"{"models": [
        {"slug": "gpt-6-astra", "name": "GPT-6-Astra", "isDefault": true, "capabilities": {
            "optionDescriptors": [{"id": "reasoningEffort", "options": [
                {"id": "low", "label": "Low", "isDefault": true},
                {"id": "ultra", "label": "Ultra"}]}]}},
        {"slug": "gpt-5-astra", "name": "GPT-5-Astra"}
    ]}"#;

    const ANTIGRAVITY_CACHE: &str = r#"{"models": [
        {"slug": "gemini-4-neon", "name": "Gemini Neon", "isDefault": true, "capabilities": {
            "optionDescriptors": [{"id": "thinking_level", "currentValue": "high", "options": [
                {"id": "low", "label": "Low"}, {"id": "high", "label": "High"}]}]}},
        {"slug": "claude-opus-5-5", "name": "Claude Opus 5.5"}
    ]}"#;

    pub fn catalog() -> ModelCatalog {
        let [claude, codex, antigravity] = &PROVIDERS;
        let mut models = parse_models(claude, CLAUDE_CACHE);
        models.extend(parse_models(codex, CODEX_CACHE));
        models.extend(parse_models(antigravity, ANTIGRAVITY_CACHE));
        ModelCatalog {
            models,
            ..ModelCatalog::default()
        }
    }

    fn controls<'a>(
        catalog: &'a ModelCatalog,
        backend: &str,
        model: &str,
        agent_arguments: &str,
    ) -> AgentControls<'a> {
        let picks = AgentPicks {
            model: (catalog.models.iter())
                .find(|offered| offered.slug == model)
                .map(Model::id),
            ..AgentPicks::default()
        };
        let expansion = Expansion {
            agent_arguments: (agent_arguments.split_whitespace())
                .map(str::to_string)
                .collect(),
            ..Expansion::default()
        };
        AgentControls::new(&picks, backend, &expansion, catalog)
    }

    fn slugs(models: &[&Model]) -> String {
        let slugs: Vec<&str> = models.iter().map(|model| model.slug.as_str()).collect();
        slugs.join(" ")
    }

    fn model_and_effort<'a>(controls: &AgentControls<'a>) -> (&'a str, &'a str) {
        (
            controls.model.map_or("", |model| &model.slug),
            controls.effort.map_or("", |level| &level.id),
        )
    }

    #[test]
    fn each_backend_offers_its_models_and_their_effort_levels() {
        let catalog = catalog();
        let claude = "claude-opus-5-6 claude-opus-5-5 claude-fable-5 claude-haiku-4-5";
        let codex = "gpt-6-astra gpt-5-astra";
        let antigravity = "gemini-4-neon claude-opus-5-5";
        let all = format!("{claude} {codex} {antigravity}");
        for (backend, model, agent_arguments, models, effort_ids) in [
            ("claude", "", "", claude, "medium high"),
            ("claude", "claude-haiku-4-5", "", claude, ""),
            ("claude", "", "--model opus[1m]", claude, "medium high"),
            ("claude", "", "--model unknown", claude, ""),
            ("codex", "", "", codex, "low ultra"),
            ("t3", "", "", &all, "medium high"),
            ("t3", "gpt-6-astra", "", &all, "low ultra"),
            ("t3", "", "--provider codex", codex, "low ultra"),
            ("t3", "", "--provider antigravity", antigravity, "low high"),
        ] {
            let controls = controls(&catalog, backend, model, agent_arguments);
            let levels: Vec<&str> = (controls.effort_levels.iter())
                .map(|level| level.id.as_str())
                .collect();
            let case = format!("{backend} {model} {agent_arguments}");
            assert_eq!(slugs(&controls.models), models, "{case}");
            assert_eq!(levels.join(" "), effort_ids, "{case}");
        }
    }

    #[test]
    fn the_backends_own_defaults_are_shown() {
        let claude_settings = serde_json::json!({
            "model": "opus[1m]",
            "effortLevel": "high",
            "modelSettings": {"claude-opus-5-5": {"effortLevel": "medium"}},
        });
        let codex_config = "model_reasoning_effort = \"ultra\"".parse().unwrap();
        let t3_settings = serde_json::json!({"defaultModelSelection": {
            "instanceId": "golem-claude-2",
            "model": "claude-opus-5-5",
            "options": [{"id": "effort", "value": "high"}],
        }, "providerInstances": {"golem-claude-2": {"driver": "claudeAgent"}}});
        let configured = ModelCatalog {
            defaults: vec![
                claude_defaults(&claude_settings),
                codex_defaults(&codex_config),
                t3_defaults(&t3_settings).unwrap(),
            ],
            ..catalog()
        };
        for (catalog, backend, model, expected) in [
            (&catalog(), "claude", "", ("claude-opus-5-6", "medium")),
            (&configured, "claude", "", ("claude-opus-5-6", "high")),
            (
                &configured,
                "claude",
                "claude-opus-5-5",
                ("claude-opus-5-5", "medium"),
            ),
            (&configured, "codex", "", ("gpt-6-astra", "ultra")),
            (&configured, "t3", "", ("claude-opus-5-5", "high")),
            (
                &configured,
                "t3",
                "claude-opus-5-6",
                ("claude-opus-5-6", "medium"),
            ),
            (&configured, "t3", "gpt-6-astra", ("gpt-6-astra", "low")),
            (
                &configured,
                "t3",
                "gemini-4-neon",
                ("gemini-4-neon", "high"),
            ),
        ] {
            let controls = controls(catalog, backend, model, "");
            assert_eq!(model_and_effort(&controls), expected, "{backend} {model}");
            assert!(controls.picked_effort.is_none());
            assert_eq!(controls.picked_model.is_none(), model.is_empty());
        }
    }

    #[test]
    fn latest_of_each_type_is_listed_after_the_default_with_used_types_first() {
        let task = |backend: &str, model: &str, started_at: &str| Task {
            backend: backend.to_string(),
            model: Some(model.to_string()),
            started_at: Some(started_at.to_string()),
            ..Task::default()
        };
        let tasks = Tasks::from([
            (
                "a".into(),
                task("claude", "claude-opus-5-5", "2026-01-01T00:00:00Z"),
            ),
            (
                "b".into(),
                task("codex", "gpt-6-astra", "2026-01-02T00:00:00Z"),
            ),
        ]);
        let used = ModelCatalog {
            recent: recent_models(&tasks),
            starred: starred_models(&serde_json::json!({"favorites": [
                {"provider": "claudeAgent", "model": "claude-haiku-4-5"},
            ]})),
            ..catalog()
        };
        let older_default = ModelCatalog {
            defaults: vec![claude_defaults(
                &serde_json::json!({"model": "claude-opus-5-5"}),
            )],
            ..catalog()
        };
        for (catalog, backend, picked, listed, suggested) in [
            (
                &used,
                "t3",
                "",
                "claude-opus-5-6 gpt-6-astra claude-haiku-4-5 claude-fable-5 gemini-4-neon \
                 claude-opus-5-5",
                "claude-opus-5-6 gpt-6-astra claude-haiku-4-5",
            ),
            (
                &used,
                "claude",
                "claude-opus-5-5",
                "claude-opus-5-6 claude-haiku-4-5 claude-fable-5 claude-opus-5-5",
                "claude-opus-5-6 claude-haiku-4-5 claude-opus-5-5",
            ),
            (
                &older_default,
                "claude",
                "",
                "claude-opus-5-5 claude-opus-5-6 claude-fable-5 claude-haiku-4-5",
                "claude-opus-5-5 claude-opus-5-6 claude-fable-5",
            ),
        ] {
            let controls = controls(catalog, backend, picked, "");
            assert_eq!(slugs(&controls.listed_models), listed);
            assert_eq!(slugs(&controls.suggested_models), suggested);
        }
    }

    #[test]
    fn alias_arguments_lock_the_model_and_effort() {
        let catalog = catalog();
        for (backend, agent_arguments, model, effort) in [
            (
                "claude",
                "--model opus --effort=high",
                Some("opus"),
                Some("high"),
            ),
            ("t3", "--effort high", None, Some("high")),
            ("codex", "-m gpt-6-astra", Some("gpt-6-astra"), None),
            (
                "codex",
                "-c model=\"new\" --config=model_reasoning_effort=ultra",
                Some("new"),
                Some("ultra"),
            ),
        ] {
            let controls = controls(&catalog, backend, "", agent_arguments);
            assert_eq!(controls.locked_model.as_deref(), model, "{agent_arguments}");
            assert_eq!(
                controls.locked_effort.as_deref(),
                effort,
                "{agent_arguments}"
            );
            assert!(controls.agent_arguments().is_empty());
        }
    }
}
