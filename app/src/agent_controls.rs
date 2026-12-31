//! The new task prompt's backend, model and effort: what each offers, and the golem arguments
//! that set them.

use std::path::Path;

use serde::Deserialize;

use crate::alias::Expansion;
use crate::board;
use crate::ledger::{BACKEND_CLAUDE, BACKEND_CODEX, BACKEND_T3, DEFAULT_T3_PROVIDER};

pub const BACKENDS: [&str; 3] = [BACKEND_CLAUDE, BACKEND_CODEX, BACKEND_T3];
pub const DEFAULT_LABEL: &str = "Default";
const MODEL_ARGUMENT: &str = "--model";
const SHORT_MODEL_ARGUMENT: &str = "-m";
const EFFORT_ARGUMENT: &str = "--effort";
const CONFIG_ARGUMENT: &str = "--config";
const SHORT_CONFIG_ARGUMENT: &str = "-c";
const CODEX_MODEL_KEY: &str = "model";
const CODEX_EFFORT_KEY: &str = "model_reasoning_effort";
/// T3 Code offers this for Claude models, but the claude CLI ignores it.
const T3_ONLY_EFFORT: &str = "ultrathink";

/// A provider, its T3 Code model cache and the option there that holds a model's effort levels.
const MODEL_CACHES: [(&str, &str, &str); 2] = [
    (BACKEND_CLAUDE, "claudeAgent.json", "effort"),
    (BACKEND_CODEX, "codex.json", "reasoningEffort"),
];

pub struct Model {
    provider: &'static str,
    pub slug: String,
    pub name: String,
    aliases: Vec<String>,
    is_default: bool,
    effort_levels: Vec<EffortLevel>,
}

#[derive(Deserialize)]
pub struct EffortLevel {
    pub id: String,
    pub label: String,
}

#[derive(Default, Deserialize)]
#[serde(default)]
struct ModelCache {
    models: Vec<serde_json::Value>,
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
struct OptionDescriptor {
    id: String,
    #[serde(default)]
    options: Vec<EffortLevel>,
}

/// The models in T3 Code's caches, which are missing when T3 Code isn't installed.
pub fn load_models(t3_home: &Path) -> Vec<Model> {
    (MODEL_CACHES.into_iter())
        .flat_map(|(provider, file_name, effort_option_id)| {
            let path = t3_home.join("caches").join(file_name);
            let text = std::fs::read_to_string(path).unwrap_or_default();
            parse_models(provider, effort_option_id, &text)
        })
        .collect()
}

fn parse_models(provider: &'static str, effort_option_id: &str, text: &str) -> Vec<Model> {
    let cache: ModelCache = serde_json::from_str(text).unwrap_or_default();
    (cache.models.into_iter())
        .filter_map(|model| serde_json::from_value::<CachedModel>(model).ok())
        .map(|model| {
            let options = model.capabilities.unwrap_or_default().option_descriptors;
            let effort_option =
                (options.into_iter()).find(|descriptor| descriptor.id == effort_option_id);
            Model {
                provider,
                slug: model.slug,
                name: model.name,
                aliases: model.aliases,
                is_default: model.is_default,
                effort_levels: effort_option.map_or(Vec::new(), |option| option.options),
            }
        })
        .collect()
}

impl Model {
    fn is_named(&self, name: &str) -> bool {
        self.slug == name || self.aliases.iter().any(|alias| alias == name)
    }
}

/// What was picked in the controls; `None` is each control's default.
#[derive(Default)]
pub struct AgentPicks {
    pub backend: Option<String>,
    pub model: Option<String>,
    pub effort: Option<String>,
}

pub struct AgentSetting {
    pub value: Option<String>,
    /// Whether the alias sets the value, so the control can't change it.
    pub is_locked: bool,
}

impl AgentSetting {
    fn new(locked: Option<String>, picked: Option<String>) -> AgentSetting {
        AgentSetting {
            is_locked: locked.is_some(),
            value: locked.or(picked),
        }
    }

    pub fn picked(self) -> Option<String> {
        self.value.filter(|_| !self.is_locked)
    }
}

pub struct AgentControls<'a> {
    pub backend: String,
    pub is_backend_locked: bool,
    pub models: Vec<&'a Model>,
    pub model: AgentSetting,
    pub effort_levels: Vec<&'a EffortLevel>,
    pub effort: AgentSetting,
    is_provider_locked: bool,
    /// An argument the alias passes that the backend's CLI doesn't have.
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
        models: &'a [Model],
    ) -> AgentControls<'a> {
        let backend = (expansion.backend.as_ref())
            .or(picks.backend.as_ref())
            .map_or(default_backend, String::as_str);
        let (is_codex, is_t3) = (backend == BACKEND_CODEX, backend == BACKEND_T3);
        let argument = |name| {
            board::agent_argument_value(&expansion.agent_arguments, name).map(str::to_string)
        };
        let codex_config = |key| {
            is_codex
                .then(|| codex_config_value(&expansion.agent_arguments, key))
                .flatten()
        };
        let locked_provider = argument(board::PROVIDER_ARGUMENT).filter(|_| is_t3);
        let locked_model = argument(MODEL_ARGUMENT)
            .or_else(|| argument(SHORT_MODEL_ARGUMENT).filter(|_| is_codex))
            .or_else(|| codex_config(CODEX_MODEL_KEY));
        let locked_effort = argument(EFFORT_ARGUMENT).or_else(|| codex_config(CODEX_EFFORT_KEY));

        // The provider of a model that isn't picked from the list.
        let default_provider = match &locked_provider {
            Some(provider) => provider.as_str(),
            None if is_t3 => DEFAULT_T3_PROVIDER,
            None => backend,
        };
        let is_any_provider = is_t3 && locked_provider.is_none();
        let models: Vec<&Model> = (models.iter())
            .filter(|model| is_any_provider || model.provider == default_provider)
            .collect();
        let picked_model = (models.iter().copied())
            .find(|model| locked_model.is_none() && picks.model.as_ref() == Some(&model.slug));
        let current_model = picked_model.or_else(|| {
            (models.iter().copied())
                .filter(|model| model.provider == default_provider)
                .find(|model| match &locked_model {
                    Some(name) => model.is_named(name),
                    None => model.is_default,
                })
        });
        let effort_levels: Vec<&EffortLevel> = (current_model.into_iter())
            .flat_map(|model| &model.effort_levels)
            .filter(|level| is_t3 || level.id != T3_ONLY_EFFORT)
            .collect();
        let picked_effort = (picks.effort.clone())
            .filter(|effort| effort_levels.iter().any(|level| level.id == *effort));

        // golem checks a t3 task's arguments itself.
        let foreign_arguments: &[&'static str] = match backend {
            BACKEND_CLAUDE => &[board::PROVIDER_ARGUMENT, SHORT_MODEL_ARGUMENT],
            BACKEND_CODEX => &[board::PROVIDER_ARGUMENT, EFFORT_ARGUMENT],
            _ => &[],
        };
        AgentControls {
            backend: backend.to_string(),
            is_backend_locked: expansion.backend.is_some(),
            model: AgentSetting::new(locked_model, picked_model.map(|model| model.slug.clone())),
            models,
            effort_levels,
            effort: AgentSetting::new(locked_effort, picked_effort),
            is_provider_locked: locked_provider.is_some(),
            unsupported_argument: (foreign_arguments.iter().copied())
                .find(|name| argument(name).is_some()),
        }
    }

    pub fn is_effort_shown(&self) -> bool {
        self.effort.is_locked || !self.effort_levels.is_empty()
    }

    pub fn model_label(&self) -> String {
        let Some(value) = &self.model.value else {
            return DEFAULT_LABEL.to_string();
        };
        let model = self.models.iter().find(|model| model.is_named(value));
        model.map_or(value, |model| &model.name).clone()
    }

    pub fn effort_label(&self) -> String {
        let Some(value) = &self.effort.value else {
            return DEFAULT_LABEL.to_string();
        };
        let level = self.effort_levels.iter().find(|level| level.id == *value);
        level.map_or(value, |level| &level.label).clone()
    }

    /// The backend's own arguments for the picked model and effort.
    pub fn agent_arguments(self) -> Vec<String> {
        let mut arguments = Vec::new();
        let is_codex = self.backend == BACKEND_CODEX;
        let is_t3 = self.backend == BACKEND_T3;
        if let Some(slug) = self.model.picked() {
            let model = self.models.iter().find(|model| model.slug == slug);
            if let Some(model) = model.filter(|_| is_t3 && !self.is_provider_locked) {
                arguments.extend([board::PROVIDER_ARGUMENT.to_string(), model.provider.into()]);
            }
            arguments.extend([MODEL_ARGUMENT.to_string(), slug]);
        }
        if let Some(effort) = self.effort.picked() {
            arguments.extend(if is_codex {
                let assignment = format!("{CODEX_EFFORT_KEY}={effort}");
                [SHORT_CONFIG_ARGUMENT.to_string(), assignment]
            } else {
                [EFFORT_ARGUMENT.to_string(), effort]
            });
        }
        arguments
    }
}

#[cfg(test)]
pub mod tests {
    use super::*;

    const CLAUDE_CACHE: &str = r#"{"models": [
        {"slug": "claude-haiku-4-5", "name": "Claude Haiku 4.5", "capabilities": {
            "optionDescriptors": [{"id": "thinking", "type": "boolean", "label": "Thinking"}]}},
        {"slug": "claude-opus-5-5", "name": "Claude Opus 5.5", "aliases": ["opus"],
         "isDefault": true, "capabilities": {"optionDescriptors": [{"id": "effort", "options": [
            {"id": "high", "label": "High"}, {"id": "max", "label": "Max"},
            {"id": "ultrathink", "label": "Ultrathink"}]}]}},
        {"name": "No slug"}
    ]}"#;
    const CODEX_CACHE: &str = r#"{"models": [
        {"slug": "gpt-6-astra", "name": "GPT-6-Astra", "isDefault": true, "capabilities": {
            "optionDescriptors": [{"id": "reasoningEffort", "options": [
                {"id": "high", "label": "High"}, {"id": "ultra", "label": "Ultra"}]}]}}
    ]}"#;

    pub fn cached_models() -> Vec<Model> {
        let mut models = parse_models(BACKEND_CLAUDE, "effort", CLAUDE_CACHE);
        models.extend(parse_models(BACKEND_CODEX, "reasoningEffort", CODEX_CACHE));
        models
    }

    fn controls<'a>(
        models: &'a [Model],
        backend: &str,
        model: Option<&str>,
        agent_arguments: &str,
    ) -> AgentControls<'a> {
        let picks = AgentPicks {
            model: model.map(str::to_string),
            ..AgentPicks::default()
        };
        let expansion = Expansion {
            agent_arguments: (agent_arguments.split_whitespace())
                .map(str::to_string)
                .collect(),
            ..Expansion::default()
        };
        AgentControls::new(&picks, backend, &expansion, models)
    }

    #[test]
    fn each_backend_offers_its_models_and_their_effort_levels() {
        let models = cached_models();
        let claude_models = "claude-haiku-4-5 claude-opus-5-5";
        let all_models = "claude-haiku-4-5 claude-opus-5-5 gpt-6-astra";
        for (backend, model, agent_arguments, slugs, effort_ids) in [
            ("claude", "", "", claude_models, "high max"),
            ("claude", "claude-haiku-4-5", "", claude_models, ""),
            ("claude", "", "--model opus", claude_models, "high max"),
            ("claude", "", "--model unknown", claude_models, ""),
            ("codex", "", "", "gpt-6-astra", "high ultra"),
            ("t3", "", "", all_models, "high max ultrathink"),
            ("t3", "gpt-6-astra", "", all_models, "high ultra"),
            (
                "t3",
                "claude-opus-5-5",
                "--provider codex",
                "gpt-6-astra",
                "high ultra",
            ),
        ] {
            let controls = controls(&models, backend, Some(model), agent_arguments);
            let offered: Vec<&str> = (controls.models.iter())
                .map(|model| model.slug.as_str())
                .collect();
            let levels: Vec<&str> = (controls.effort_levels.iter())
                .map(|level| level.id.as_str())
                .collect();
            let case = format!("{backend} {model} {agent_arguments}");
            assert_eq!(offered.join(" "), slugs, "{case}");
            assert_eq!(levels.join(" "), effort_ids, "{case}");
        }
    }

    #[test]
    fn without_a_model_list_only_the_default_is_offered() {
        for backend in BACKENDS {
            let controls = controls(&[], backend, Some("claude-opus-5-5"), "");
            assert!(controls.models.is_empty());
            assert_eq!(controls.model_label(), DEFAULT_LABEL);
            assert!(!controls.is_effort_shown());
        }
    }

    #[test]
    fn alias_arguments_lock_the_model_and_effort() {
        let models = cached_models();
        let cases = [
            (
                "claude",
                "--model opus --effort=max",
                "Claude Opus 5.5",
                "Max",
            ),
            ("t3", "--effort high", DEFAULT_LABEL, "High"),
            ("codex", "-m gpt-6-astra", "GPT-6-Astra", DEFAULT_LABEL),
            (
                "codex",
                "-c model=\"new\" --config=model_reasoning_effort=ultra",
                "new",
                "ultra",
            ),
        ];
        for (backend, agent_arguments, model_label, effort_label) in cases {
            let controls = controls(&models, backend, None, agent_arguments);
            assert_eq!(controls.model_label(), model_label, "{agent_arguments}");
            assert_eq!(controls.effort_label(), effort_label, "{agent_arguments}");
            assert_eq!(controls.model.is_locked, model_label != DEFAULT_LABEL);
            assert_eq!(controls.effort.is_locked, effort_label != DEFAULT_LABEL);
            assert!(controls.agent_arguments().is_empty());
        }
    }
}
