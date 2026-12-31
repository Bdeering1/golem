//! Aliases from golem's `config.toml`, and what `golem run` would queue for them.
//! golem expands the alias itself when the task is queued; this is only for showing it first.

use std::path::Path;
use std::sync::LazyLock;

use regex::Regex;

use crate::golem_cli;
use crate::ledger;

const GOLEM_CONFIG_FILE_NAME: &str = "config.toml";
pub const AGENT_ARGUMENTS_SEPARATOR: &str = "--";
pub const RESET_TIME: &str = "reset";
const DIRECTORY_OPTION: &str = "-C";
/// The CLI runs these rather than an alias with the same name.
const BUILT_IN_COMMANDS: [&str; 21] = [
    "run",
    "pickup",
    "close",
    "continue",
    "show",
    "watch",
    "wait",
    "cancel",
    "retry",
    "reschedule",
    "delete",
    "prune",
    "list",
    "board",
    "alias",
    "worktree",
    "window",
    "account",
    "app",
    "agent",
    "uninstall",
];
/// The `golem run` options that take one value.
const VALUE_OPTIONS: [&str; 9] = [
    "--backend",
    "--file",
    "--label",
    "--env",
    "--account",
    "--gate",
    "--setup",
    "--at",
    "--after",
];

/// What a backslash escapes between double quotes, in a shell and in Python's `shlex`, which
/// golem splits alias templates with.
pub const SHELL_QUOTE_ESCAPES: &str = "\"\\$`\n";
const TEMPLATE_QUOTE_ESCAPES: &str = "\"\\";

static PLACEHOLDER_PATTERN: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"\{(\d+)\}").expect("pattern is valid"));

pub struct GolemConfig {
    pub aliases: Vec<Alias>,
    pub default_backend: String,
}

#[derive(Clone)]
pub struct Alias {
    pub name: String,
    template: Vec<String>,
}

#[derive(Clone, Debug, PartialEq)]
pub enum AliasTiming {
    Now,
    Reset,
    At(String),
    After(String),
}

#[derive(Debug, Default, PartialEq)]
pub struct Expansion {
    /// The alias's `-C`, which golem resolves against the folder it runs in.
    pub directory: Option<String>,
    pub prompt: String,
    pub then: Vec<String>,
    pub timing: Option<AliasTiming>,
    pub backend: Option<String>,
    /// What follows `--`, which golem passes to the agent.
    pub agent_arguments: Vec<String>,
}

pub fn load_config() -> GolemConfig {
    let path = golem_cli::config_directory().join(GOLEM_CONFIG_FILE_NAME);
    parse_config(&std::fs::read_to_string(path).unwrap_or_default())
}

pub fn parse_config(text: &str) -> GolemConfig {
    let table = text.parse::<toml::Table>().unwrap_or_default();
    let aliases = table.get("aliases").and_then(toml::Value::as_table);
    let default_backend = table.get("default_backend").and_then(toml::Value::as_str);
    GolemConfig {
        aliases: (aliases.into_iter().flatten())
            .filter(|(name, _)| !BUILT_IN_COMMANDS.contains(&name.as_str()))
            .filter_map(|(name, template)| Alias::new(name, template.as_str()?))
            .collect(),
        default_backend: default_backend
            .unwrap_or(ledger::BACKEND_CLAUDE)
            .to_string(),
    }
}

/// Splits text as a POSIX shell would, or returns `None` when a quote or escape is unfinished.
/// Between double quotes, a backslash escapes only `quote_escapes`.
pub fn split_words(text: &str, quote_escapes: &str) -> Option<Vec<String>> {
    let mut words = Vec::new();
    let mut word: Option<String> = None;
    let mut chars = text.chars();
    while let Some(char) = chars.next() {
        if char.is_whitespace() {
            words.extend(word.take());
            continue;
        }
        let word = word.get_or_insert_default();
        match char {
            '\'' => loop {
                match chars.next()? {
                    '\'' => break,
                    quoted => word.push(quoted),
                }
            },
            '"' => loop {
                match chars.next()? {
                    '"' => break,
                    '\\' => match chars.next()? {
                        other if !quote_escapes.contains(other) => word.extend(['\\', other]),
                        '\n' => {}
                        escaped => word.push(escaped),
                    },
                    quoted => word.push(quoted),
                }
            },
            '\\' => word.extend(Some(chars.next()?).filter(|escaped| *escaped != '\n')),
            _ => word.push(char),
        }
    }
    words.extend(word);
    Some(words)
}

/// The words before and after the first `--`, which separates golem's arguments from the agent's.
pub fn split_agent_arguments(words: &[String]) -> (&[String], &[String]) {
    match (words.iter()).position(|word| word == AGENT_ARGUMENTS_SEPARATOR) {
        Some(index) => (&words[..index], &words[index + 1..]),
        None => (words, &[]),
    }
}

/// The last `-C` directory and the words after `golem run`, or `None` when they run another
/// command.
fn split_run_command(mut words: &[String]) -> Option<(Option<&str>, &[String])> {
    let mut directory = None;
    while let Some(value) = (words.first()).and_then(|word| word.strip_prefix(DIRECTORY_OPTION)) {
        words = &words[1..];
        directory = Some(value.strip_prefix('=').unwrap_or(value));
        if value.is_empty() {
            directory = Some(words.first()?);
            words = &words[1..];
        }
    }
    let (command, arguments) = words.split_first()?;
    (command == "run").then_some((directory, arguments))
}

/// Whether `golem run` reads this word as an option; text with a space is a value.
fn is_option(word: &str) -> bool {
    let name = word.split('=').next().unwrap_or(word);
    let is_known = VALUE_OPTIONS.contains(&name) || name == "--then";
    is_known || (word.len() > 1 && word.starts_with('-') && !word.contains(' '))
}

fn parse_run_command(words: &[String], folder: Option<&Path>) -> Option<Expansion> {
    let (directory, arguments) = split_run_command(words)?;
    let folder = (folder.unwrap_or(Path::new(""))).join(directory.unwrap_or_default());
    let mut expansion = Expansion {
        directory: directory.map(str::to_string),
        ..Expansion::default()
    };
    let mut prompt: Option<String> = None;
    let mut words = arguments.iter().peekable();
    while let Some(word) = words.next() {
        if !is_option(word) {
            prompt.get_or_insert_with(|| word.clone());
            continue;
        }
        let (name, inline_value) = match word.split_once('=') {
            Some((name, value)) => (name, Some(value.to_string())),
            None => (word.as_str(), None),
        };
        if name == "--now" {
            expansion.timing = Some(AliasTiming::Now);
        } else if name == "--then" {
            // `--then LABEL PROMPT` or `--then PROMPT`: the prompt comes last.
            let mut step = inline_value;
            if step.is_none() {
                while let Some(value) = words.next_if(|word| !is_option(word)) {
                    step = Some(value.clone());
                }
            }
            expansion.then.extend(step);
        } else if VALUE_OPTIONS.contains(&name) {
            let value = inline_value
                .or_else(|| words.next().cloned())
                .unwrap_or_default();
            match name {
                "--backend" => expansion.backend = Some(value),
                "--at" if value.eq_ignore_ascii_case(RESET_TIME) => {
                    expansion.timing = Some(AliasTiming::Reset);
                }
                "--at" => expansion.timing = Some(AliasTiming::At(value)),
                "--after" => expansion.timing = Some(AliasTiming::After(value)),
                "--file" => {
                    let path = folder.join(&value);
                    prompt = Some(std::fs::read_to_string(path).unwrap_or(value));
                }
                _ => {}
            }
        }
    }
    expansion.prompt = prompt.unwrap_or_default();
    Some(expansion)
}

impl Alias {
    /// `None` when the template doesn't queue a task.
    fn new(name: &str, template: &str) -> Option<Alias> {
        // golem rejects a template it can't split, so its preview only needs to be close.
        let template = split_words(template, TEMPLATE_QUOTE_ESCAPES)
            .unwrap_or_else(|| template.split_whitespace().map(str::to_string).collect());
        split_run_command(&template)?;
        Some(Alias {
            name: name.to_string(),
            template,
        })
    }

    pub fn required_argument_count(&self) -> usize {
        (self.template.iter())
            .flat_map(|word| PLACEHOLDER_PATTERN.captures_iter(word))
            .filter_map(|captures| captures[1].parse().ok())
            .max()
            .unwrap_or(0)
    }

    /// What golem queues for the alias with these arguments. Placeholders without an argument
    /// stay as they are.
    pub fn expand(&self, arguments: &[String], folder: Option<&Path>) -> Expansion {
        let (template, agent_template) = split_agent_arguments(&self.template);
        let extra_arguments = arguments.iter().skip(self.required_argument_count());
        let substitute = |word: &String| {
            PLACEHOLDER_PATTERN
                .replace_all(word, |captures: &regex::Captures| {
                    let number = captures[1].parse::<usize>().unwrap_or(0);
                    let argument = number.checked_sub(1).and_then(|index| arguments.get(index));
                    argument.map_or(captures[0].to_string(), String::clone)
                })
                .into_owned()
        };
        let words: Vec<String> = (template.iter().map(substitute))
            .chain(extra_arguments.cloned())
            .collect();
        Expansion {
            agent_arguments: agent_template.iter().map(substitute).collect(),
            ..parse_run_command(&words, folder).unwrap_or_default()
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn words(words: &[&str]) -> Vec<String> {
        words.iter().map(|word| word.to_string()).collect()
    }

    #[test]
    fn split_words_splits_like_a_shell() {
        let cases: [(&str, Option<&[&str]>); 6] = [
            (
                "#190 'a b' \"c \\\"d\\\"\"",
                Some(&["#190", "a b", "c \"d\""]),
            ),
            ("a\\ b\nc", Some(&["a b", "c"])),
            ("x\"y z\"'!' ''", Some(&["xy z!", ""])),
            ("  ", Some(&[])),
            ("don't", None),
            ("a\\", None),
        ];
        for (text, expected) in cases {
            assert_eq!(
                split_words(text, SHELL_QUOTE_ESCAPES),
                expected.map(words),
                "{text}"
            );
        }
    }

    #[test]
    fn config_lists_only_aliases_that_queue_tasks() {
        let config = parse_config(
            "default_backend = \"t3\"\n[aliases]\nimpl = 'run \"/impl {1}\"'\n\
             here = '-C /work run'\nfinished = 'list --all'\nwatch = 'run x'\n",
        );
        let mut names: Vec<&str> = (config.aliases.iter())
            .map(|alias| alias.name.as_str())
            .collect();
        names.sort();
        assert_eq!(names, ["here", "impl"]);
        assert_eq!(config.default_backend, "t3");
        assert_eq!(parse_config("").default_backend, "claude");
    }

    fn expansion(prompt: &str, then: &[&str], timing: Option<AliasTiming>) -> Expansion {
        Expansion {
            prompt: prompt.to_string(),
            then: words(then),
            timing,
            ..Expansion::default()
        }
    }

    #[test]
    fn alias_expands_to_what_golem_run_queues() {
        let at = AliasTiming::At("9pm".to_string());
        let after = AliasTiming::After("gol1".to_string());
        let cases: [(&str, &[&str], Expansion); 6] = [
            (
                "run --label {1} \"/impl {1} {2}\" --gate 'make test' --then /review \
                 --then fix \"/fix {1}\" -- --model {2}",
                &["#190", "a b"],
                Expansion {
                    agent_arguments: words(&["--model", "a b"]),
                    ..expansion("/impl #190 a b", &["/review", "/fix #190"], None)
                },
            ),
            (
                "run \"/impl {1} \\$5\" --now",
                &[],
                expansion("/impl {1} \\$5", &[], Some(AliasTiming::Now)),
            ),
            (
                "run --backend codex",
                &["fix it", "--at", "9pm", "--then=- check it"],
                Expansion {
                    backend: Some("codex".to_string()),
                    ..expansion("fix it", &["- check it"], Some(at))
                },
            ),
            (
                "-C /work -C={1} run x --at=reset",
                &["app"],
                Expansion {
                    directory: Some("app".to_string()),
                    ..expansion("x", &[], Some(AliasTiming::Reset))
                },
            ),
            ("run x --after gol1", &[], expansion("x", &[], Some(after))),
            (
                "run --auto-pickup \"-- keep going\"",
                &[],
                expansion("-- keep going", &[], None),
            ),
        ];
        for (template, arguments, expected) in cases {
            let alias = Alias::new("alias", template).unwrap();
            assert_eq!(
                alias.expand(&words(arguments), None),
                expected,
                "{template}"
            );
        }
    }
}
