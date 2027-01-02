//! The new task prompt's contents: its steps, folder, agent and timing, and the golem run they
//! make.

use std::collections::HashMap;
use std::path::Path;

use crate::agent_controls::{AgentControls, AgentPicks, BACKENDS, Model, ModelCatalog, ModelId};
use crate::alias::{self, Alias, AliasTiming, Expansion, GolemConfig};
use crate::board;
use crate::ledger::Tasks;

/// Folders shown until a search is typed, so the row for the folder dialog stays close.
const RECENT_FOLDER_LIMIT: usize = 10;
const UNCLOSED_QUOTE_TEXT: &str = "Unclosed quote after the alias";

#[derive(Default)]
pub struct TextInput {
    pub text: String,
    /// Bytes from the end of the text, like `edit_input` counts them.
    pub caret: usize,
    pub anchor: Option<usize>,
}

impl TextInput {
    pub fn is_blank(&self) -> bool {
        self.text.trim().is_empty()
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Field {
    Step(usize),
    Folder,
    Backend,
    Model,
    Effort,
    Timing,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Timing {
    Now,
    Reset,
    /// The time typed in the timing control.
    At,
}

pub const TIMINGS: [Timing; 3] = [Timing::Now, Timing::Reset, Timing::At];

#[derive(Debug, PartialEq)]
pub struct RunRequest {
    pub folder: String,
    /// The agent prompt, when `golem run` takes it rather than an alias.
    pub prompt: Option<String>,
    pub arguments: Vec<String>,
}

#[derive(Default)]
pub struct Picker {
    pub query: TextInput,
    /// The highlighted row. The folder picker's last row opens the folder dialog.
    pub index: usize,
}

pub struct NewTask {
    pub id: u64,
    pub config: GolemConfig,
    /// The picked alias, whose arguments the first step then holds.
    pub alias: Option<Alias>,
    /// The prompt, then the steps that run after it.
    pub steps: Vec<TextInput>,
    pub field: Field,
    folder_times: FolderTimes,
    /// `None` until one is picked.
    pub folder: Option<String>,
    pub folder_picker: Option<Picker>,
    pub catalog: ModelCatalog,
    agent_picks: AgentPicks,
    pub model_picker: Option<Picker>,
    pub timing: Timing,
    pub time: TextInput,
    pub match_index: usize,
    pub is_queuing: bool,
    pub is_choosing_folder: bool,
}

/// Whether a setup script picked the task's folder, for it or for a step before it.
fn is_folder_from_setup(tasks: &Tasks, task_id: &str) -> bool {
    let mut current = tasks.get(task_id);
    while let Some(task) = current {
        if task.setup_complete {
            return true;
        }
        current = task.after.as_ref().and_then(|parent| tasks.get(parent));
    }
    false
}

/// When each folder was last used, in seconds since the epoch.
pub type FolderTimes = HashMap<String, f64>;

pub fn task_folder_times(tasks: &Tasks) -> FolderTimes {
    let mut folder_times = FolderTimes::new();
    for (task_id, task) in tasks {
        if is_folder_from_setup(tasks, task_id) {
            continue;
        }
        let time = task.started_at.as_deref().or(task.due_at.as_deref());
        let latest = folder_times.entry(task.cwd.clone()).or_default();
        *latest = latest.max(board::timestamp_seconds(time));
    }
    folder_times
}

/// Whether the folder is in a git worktree added to another checkout. A submodule's `.git` is a
/// file too, but it points elsewhere.
fn is_in_linked_worktree(folder: &Path) -> bool {
    let git_path = (folder.ancestors().map(|ancestor| ancestor.join(".git"))).find(|p| p.exists());
    git_path
        .and_then(|path| std::fs::read_to_string(path).ok())
        .is_some_and(|text| text.contains("/worktrees/"))
}

/// The folder's name and its parent's path.
pub fn folder_text(folder: &str) -> (String, String) {
    let path = Path::new(folder);
    let name = path.file_name().unwrap_or(path.as_os_str());
    let parent = path.parent().map(|parent| parent.display().to_string());
    (
        name.to_string_lossy().into_owned(),
        board::display_directory(&parent.unwrap_or_default()),
    )
}

impl NewTask {
    pub fn new(id: u64, config: GolemConfig, catalog: ModelCatalog) -> NewTask {
        NewTask {
            id,
            config,
            alias: None,
            steps: vec![TextInput::default()],
            field: Field::Step(0),
            folder_times: FolderTimes::new(),
            folder: None,
            folder_picker: None,
            catalog,
            agent_picks: AgentPicks::default(),
            model_picker: None,
            timing: Timing::Now,
            time: TextInput::default(),
            match_index: 0,
            is_queuing: false,
            is_choosing_folder: false,
        }
    }

    pub fn is_blank(&self) -> bool {
        self.alias.is_none() && self.steps.iter().all(TextInput::is_blank)
    }

    // ---- folders ----------------------------------------------------------------------------

    /// Lists more folders, except git worktrees and those that no longer exist. Keeps the
    /// picker's highlighted row highlighted while it's listed.
    pub fn add_folders(&mut self, folder_times: FolderTimes) {
        let index = self.folder_picker.as_ref().map(|picker| picker.index);
        let previous: Vec<String> = (self.folder_matches().into_iter())
            .map(str::to_string)
            .collect();
        for (folder, time) in folder_times {
            let path = Path::new(&folder);
            if path.is_dir() && !is_in_linked_worktree(path) {
                let latest = self.folder_times.entry(folder).or_insert(time);
                *latest = latest.max(time);
            }
        }
        let matches = self.folder_matches();
        let new_index = match index.and_then(|index| previous.get(index)) {
            Some(highlighted) => matches.iter().position(|folder| folder == highlighted),
            None if previous.is_empty() => Some(0),
            None => Some(matches.len()),
        };
        if let Some(picker) = self.folder_picker.as_mut() {
            picker.index = new_index.unwrap_or(0);
        }
    }

    /// Uses the folder, and keeps it near the top so the reopened picker shows it.
    pub fn pick_folder(&mut self, folder: String) {
        self.folder_times.insert(folder.clone(), f64::INFINITY);
        self.folder = Some(folder);
        self.close_folder_picker();
    }

    /// Opens the picker with `highlighted` highlighted if it's listed, or else the first folder.
    pub fn open_folder_picker(&mut self, highlighted: Option<&str>) {
        self.folder_picker = None;
        let index = (self.folder_matches().iter()).position(|folder| Some(*folder) == highlighted);
        self.folder_picker = Some(Picker {
            index: index.unwrap_or(0),
            ..Picker::default()
        });
    }

    pub fn close_folder_picker(&mut self) {
        self.folder_picker = None;
        self.field = Field::Step(0);
    }

    /// The most recently used folders, or while searching, every folder whose path contains the
    /// search, those whose name does first.
    pub fn folder_matches(&self) -> Vec<&str> {
        let query = self.folder_picker.as_ref().map(|picker| &picker.query.text);
        let query = query.map_or(String::new(), |query| query.trim().to_lowercase());
        let is_match = |text: String| text.to_lowercase().contains(&query);
        let mut matches: Vec<(&str, f64)> = (self.folder_times.iter())
            .filter(|(folder, _)| is_match(board::display_directory(folder)))
            .map(|(folder, time)| (folder.as_str(), *time))
            .collect();
        matches.sort_by(|(folder, time), (other, other_time)| {
            other_time.total_cmp(time).then_with(|| folder.cmp(other))
        });
        matches.sort_by_key(|(folder, _)| !is_match(folder_text(folder).0));
        if query.is_empty() {
            matches.truncate(RECENT_FOLDER_LIMIT);
        }
        matches.into_iter().map(|(folder, _)| folder).collect()
    }

    // ---- pickers ----------------------------------------------------------------------------

    /// The open picker, which covers the prompt.
    pub fn picker(&self) -> Option<&Picker> {
        self.folder_picker.as_ref().or(self.model_picker.as_ref())
    }

    pub fn picker_mut(&mut self) -> Option<&mut Picker> {
        self.folder_picker.as_mut().or(self.model_picker.as_mut())
    }

    pub fn move_picker_highlight(&mut self, delta: isize) {
        let row_count = if self.folder_picker.is_some() {
            self.folder_matches().len() + 1
        } else {
            self.model_matches().len()
        };
        if let Some(picker) = self.picker_mut().filter(|_| row_count > 0) {
            picker.index = wrapped_index(picker.index, delta, row_count);
        }
    }

    // ---- agent ------------------------------------------------------------------------------

    pub fn agent_controls(&self) -> AgentControls<'_> {
        AgentControls::new(
            &self.agent_picks,
            &self.config.default_backend,
            &self.expansion().unwrap_or_default(),
            &self.catalog,
        )
    }

    /// Forgets the picked model and effort when the controls no longer offer them.
    fn drop_unoffered_picks(&mut self) {
        let controls = self.agent_controls();
        let model = controls.picked_model.map(Model::id);
        let effort = controls.picked_effort.map(|level| level.id.clone());
        self.agent_picks.model = model;
        self.agent_picks.effort = effort;
    }

    pub fn pick_backend(&mut self, index: usize) {
        self.agent_picks.backend = Some(BACKENDS[index].to_string());
        self.drop_unoffered_picks();
    }

    pub fn move_backend(&mut self, delta: isize) {
        let backend = self.agent_controls().backend;
        let index = BACKENDS.iter().position(|name| *name == backend);
        self.pick_backend(wrapped_index(index.unwrap_or(0), delta, BACKENDS.len()));
    }

    fn set_model(&mut self, model_id: ModelId) {
        self.agent_picks.model = Some(model_id);
        self.drop_unoffered_picks();
    }

    /// Picks a suggested model, or opens the full list from the choice after them.
    pub fn pick_suggested_model(&mut self, index: usize) {
        let controls = self.agent_controls();
        match controls.suggested_models.get(index) {
            Some(model) => {
                let model_id = model.id();
                self.set_model(model_id);
            }
            None => self.open_model_picker(),
        }
    }

    pub fn move_model(&mut self, delta: isize) {
        let controls = self.agent_controls();
        let model_id = controls.model.map(Model::id);
        let index =
            (controls.suggested_models.iter()).position(|model| Some(model.id()) == model_id);
        let count = controls.suggested_models.len();
        self.pick_suggested_model(next_index(index, delta, count));
    }

    pub fn pick_effort(&mut self, index: usize) {
        let id = self.agent_controls().effort_levels[index].id.clone();
        self.agent_picks.effort = Some(id);
    }

    pub fn move_effort(&mut self, delta: isize) {
        let controls = self.agent_controls();
        let id = controls.effort.map(|level| &level.id);
        let index = (controls.effort_levels.iter()).position(|level| Some(&level.id) == id);
        let count = controls.effort_levels.len();
        self.pick_effort(next_index(index, delta, count));
    }

    /// The models that match the picker's search, which covers older versions too.
    pub fn model_matches(&self) -> Vec<&Model> {
        let controls = self.agent_controls();
        let query = self.model_picker.as_ref().map(|picker| &picker.query.text);
        let query = query.map_or(String::new(), |query| query.trim().to_lowercase());
        if query.is_empty() {
            return controls.listed_models;
        }
        let is_match = |text: &str| text.to_lowercase().contains(&query);
        (controls.models.into_iter())
            .filter(|model| {
                is_match(&model.name) || is_match(&model.slug) || is_match(model.provider)
            })
            .collect()
    }

    pub fn open_model_picker(&mut self) {
        self.model_picker = None;
        let model_id = self.agent_controls().model.map(Model::id);
        let index = (self.model_matches().iter()).position(|model| Some(model.id()) == model_id);
        self.model_picker = Some(Picker {
            index: index.unwrap_or(0),
            ..Picker::default()
        });
    }

    /// Picks the model in this row of the picker, if the search left any.
    pub fn pick_model(&mut self, index: usize) {
        let Some(model_id) = (self.model_matches().get(index)).map(|model| model.id()) else {
            return;
        };
        self.model_picker = None;
        self.set_model(model_id);
    }

    // ---- fields -----------------------------------------------------------------------------

    /// The folder comes first, so Shift-Tab from the prompt reaches it.
    fn fields(&self) -> Vec<Field> {
        let controls = self.agent_controls();
        let is_model_open = controls.locked_model.is_none() && !controls.models.is_empty();
        let is_effort_open = controls.locked_effort.is_none() && !controls.effort_levels.is_empty();
        let agent = [
            (Field::Backend, !controls.is_backend_locked),
            (Field::Model, is_model_open),
            (Field::Effort, is_effort_open),
        ];
        let agent = (agent.into_iter()).filter_map(|(field, is_open)| is_open.then_some(field));
        let steps = (0..self.steps.len()).map(Field::Step);
        let timing = (self.locked_timing().is_none()).then_some(Field::Timing);
        let folder = (!self.is_folder_locked()).then_some(Field::Folder);
        (folder.into_iter())
            .chain(steps)
            .chain(agent)
            .chain(timing)
            .collect()
    }

    pub fn move_field(&mut self, delta: isize) {
        let fields = self.fields();
        let index = (fields.iter())
            .position(|field| *field == self.field)
            .unwrap_or(0);
        self.field = fields[wrapped_index(index, delta, fields.len())];
    }

    pub fn move_timing(&mut self, delta: isize) {
        let index = (TIMINGS.iter())
            .position(|timing| *timing == self.timing)
            .unwrap_or(0);
        self.timing = TIMINGS[wrapped_index(index, delta, TIMINGS.len())];
    }

    pub fn input(&self) -> Option<&TextInput> {
        if let Some(picker) = self.picker() {
            return Some(&picker.query);
        }
        match self.field {
            Field::Step(index) => self.steps.get(index),
            Field::Timing if self.timing == Timing::At => Some(&self.time),
            _ => None,
        }
    }

    pub fn input_mut(&mut self) -> Option<&mut TextInput> {
        if self.picker().is_some() {
            return self.picker_mut().map(|picker| &mut picker.query);
        }
        match self.field {
            Field::Step(index) => self.steps.get_mut(index),
            Field::Timing if self.timing == Timing::At => Some(&mut self.time),
            _ => None,
        }
    }

    /// Adds a step after the one being edited, or else after the last.
    pub fn add_step(&mut self) {
        let index = match self.field {
            Field::Step(index) => index + 1,
            _ => self.steps.len(),
        };
        self.steps.insert(index, TextInput::default());
        self.field = Field::Step(index);
    }

    /// Removes the step being edited if it's empty, except the first. Returns whether it did.
    pub fn remove_empty_step(&mut self) -> bool {
        let Field::Step(index) = self.field else {
            return false;
        };
        if index == 0 || !self.steps[index].text.is_empty() {
            return false;
        }
        self.steps.remove(index);
        self.field = Field::Step(index - 1);
        true
    }

    // ---- aliases ----------------------------------------------------------------------------

    fn first_word(&self) -> &str {
        let text = &self.steps[0].text;
        text.split_whitespace().next().unwrap_or("")
    }

    /// The aliases the first word could become while the caret is in it.
    pub fn matches(&self) -> Vec<&Alias> {
        let prompt = &self.steps[0];
        let caret_index = prompt.text.len() - prompt.caret.min(prompt.text.len());
        let typed = prompt.text[..caret_index].trim_start();
        let is_in_first_word = !typed.is_empty() && !typed.contains(char::is_whitespace);
        if self.alias.is_some() || self.field != Field::Step(0) || !is_in_first_word {
            return Vec::new();
        }
        let word = self.first_word();
        let mut matches: Vec<&Alias> = (self.config.aliases.iter())
            .filter(|alias| alias.name.starts_with(word))
            .collect();
        matches.sort_by_key(|alias| alias.name != word);
        matches
    }

    /// Picks a match, which takes the first word's place.
    pub fn pick_alias(&mut self, alias: Alias) {
        let text = &self.steps[0].text;
        let arguments = text.trim_start()[self.first_word().len()..].trim_start();
        self.steps[0] = TextInput {
            text: arguments.to_string(),
            caret: arguments.len(),
            anchor: None,
        };
        self.alias = Some(alias);
        self.match_index = 0;
    }

    /// Turns the picked alias back into text if the caret is right after it. Returns whether it
    /// did.
    pub fn unpick_alias(&mut self) -> bool {
        let prompt = &self.steps[0];
        let is_after_alias = self.folder_picker.is_none()
            && self.field == Field::Step(0)
            && prompt.caret == prompt.text.len()
            && prompt.anchor.is_none_or(|anchor| anchor == prompt.caret);
        let Some(alias) = self.alias.take_if(|_| is_after_alias) else {
            return false;
        };
        let text = format!("{} {}", alias.name, prompt.text);
        self.steps[0] = TextInput {
            caret: text.len() - alias.name.len(),
            text,
            anchor: None,
        };
        true
    }

    /// What the alias queues, or `None` when the text is a plain agent prompt.
    pub fn expansion(&self) -> Option<Expansion> {
        let alias = self.alias.as_ref()?;
        let text = &self.steps[0].text;
        // A quote still being typed counts as closed.
        let words = ["", "\"", "'"]
            .iter()
            .find_map(|quote| {
                alias::split_words(&format!("{text}{quote}"), alias::SHELL_QUOTE_ESCAPES)
            })
            .unwrap_or_default();
        let (arguments, agent_arguments) = alias::split_agent_arguments(&words);
        let mut expansion = alias.expand(arguments, self.folder.as_deref().map(Path::new));
        (expansion.agent_arguments).extend_from_slice(agent_arguments);
        Some(expansion)
    }

    /// The timing the alias sets, which the timing control can't change.
    pub fn locked_timing(&self) -> Option<AliasTiming> {
        self.expansion()?.timing
    }

    /// Whether the alias sets the whole folder path, so picking another changes nothing.
    pub fn is_folder_locked(&self) -> bool {
        let directory = self.expansion().and_then(|expansion| expansion.directory);
        directory.is_some_and(|directory| Path::new(&directory).is_absolute())
    }

    /// The folder the task runs in: the picked one, or where the alias's `-C` leads from it.
    pub fn effective_folder(&self) -> Option<String> {
        let folder = self.folder.clone()?;
        let Some(directory) = self.expansion().and_then(|expansion| expansion.directory) else {
            return Some(folder);
        };
        let path = Path::new(&folder).join(directory);
        let path = path.canonicalize().unwrap_or(path);
        Some(path.to_string_lossy().into_owned())
    }

    // ---- queuing ----------------------------------------------------------------------------

    /// The golem run for this task in `folder`, or why it can't be made.
    pub fn run_request(&self, folder: &str) -> Result<RunRequest, String> {
        let controls = self.agent_controls();
        if let Some(argument) = controls.unsupported_argument {
            return Err(format!("{} doesn't accept {argument}", controls.backend));
        }
        let mut options: Vec<String> = (self.steps.iter().skip(1))
            .filter(|step| !step.is_blank())
            .map(|step| format!("--then={}", step.text))
            .collect();
        if self.locked_timing().is_none() {
            options.extend(match self.timing {
                Timing::Now => None,
                Timing::Reset => Some(format!("--at={}", alias::RESET_TIME)),
                Timing::At => Some(format!("--at={}", self.time.text.trim())),
            });
        }
        if !controls.is_backend_locked && controls.backend != self.config.default_backend {
            options.push(format!("--backend={}", controls.backend));
        }
        let picked_arguments = controls.agent_arguments();
        let folder = folder.to_string();
        let text = &self.steps[0].text;
        let Some(alias) = &self.alias else {
            return Ok(RunRequest {
                folder,
                prompt: Some(text.clone()),
                arguments: with_agent_arguments(options, picked_arguments),
            });
        };
        let words =
            alias::split_words(text, alias::SHELL_QUOTE_ESCAPES).ok_or(UNCLOSED_QUOTE_TEXT)?;
        let (alias_arguments, agent_arguments) = alias::split_agent_arguments(&words);
        // golem would take an option for a missing argument; without options it reports it.
        if alias_arguments.len() < alias.required_argument_count() {
            options.clear();
        }
        let mut arguments = vec![alias.name.clone()];
        arguments.extend(alias_arguments.iter().cloned());
        arguments.extend(options);
        let agent_arguments = [agent_arguments, &picked_arguments].concat();
        Ok(RunRequest {
            folder,
            prompt: None,
            arguments: with_agent_arguments(arguments, agent_arguments),
        })
    }
}

fn with_agent_arguments(mut arguments: Vec<String>, agent_arguments: Vec<String>) -> Vec<String> {
    if !agent_arguments.is_empty() {
        arguments.push(alias::AGENT_ARGUMENTS_SEPARATOR.to_string());
        arguments.extend(agent_arguments);
    }
    arguments
}

pub fn wrapped_index(index: usize, delta: isize, count: usize) -> usize {
    (index as isize + delta).rem_euclid(count as isize) as usize
}

/// The choice to move to, which is at either end when none is highlighted.
fn next_index(current: Option<usize>, delta: isize, count: usize) -> usize {
    let start = if delta > 0 { count - 1 } else { 0 };
    wrapped_index(current.unwrap_or(start), delta, count)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::agent_controls;
    use crate::ledger::Task;

    const CONFIG: &str = "default_backend = 't3'\n[aliases]\nimpl = 'run \"/impl {1}\" --then /review'\n\
        impl-now = 'run \"/impl {1}\" --now'\n\
        fixed = '-C /missing/work run x'\nnested = '-C {1} run --file notes.md'\n\
        astra = 'run --backend codex x -- --model gpt-6-astra'\n\
        deep = 'run x -- --effort high'\n";

    fn new_task(steps: &[&str]) -> NewTask {
        let config = alias::parse_config(CONFIG);
        let mut new_task = NewTask::new(1, config, agent_controls::tests::catalog());
        new_task.steps = (steps.iter())
            .map(|text| TextInput {
                text: text.to_string(),
                ..TextInput::default()
            })
            .collect();
        new_task
    }

    fn pick_alias(new_task: &mut NewTask, name: &str) {
        let alias = (new_task.config.aliases.iter()).find(|alias| alias.name == name);
        new_task.pick_alias(alias.unwrap().clone());
    }

    fn match_names(new_task: &NewTask) -> Vec<&str> {
        (new_task.matches().into_iter())
            .map(|alias| alias.name.as_str())
            .collect()
    }

    #[test]
    fn plain_text_is_queued_unchanged_with_its_steps() {
        let text = " impl \"it\"\n- don't {1}";
        let request = new_task(&[text, "impl 1", " "]).run_request("/work");
        assert_eq!(
            request,
            Ok(RunRequest {
                folder: "/work".to_string(),
                prompt: Some(text.to_string()),
                arguments: vec!["--then=impl 1".to_string()],
            })
        );
    }

    #[test]
    fn alias_is_queued_with_its_arguments_then_the_added_options() {
        let cases: [(&str, Timing, &[&str]); 4] = [
            (
                "impl 'a b' --label x -- --effort high",
                Timing::Reset,
                &[
                    "impl",
                    "a b",
                    "--label",
                    "x",
                    "--then=check",
                    "--at=reset",
                    "--",
                    "--effort",
                    "high",
                ],
            ),
            ("impl 1", Timing::Now, &["impl", "1", "--then=check"]),
            (
                "impl-now 1",
                Timing::Reset,
                &["impl-now", "1", "--then=check"],
            ),
            ("impl", Timing::Reset, &["impl"]),
        ];
        for (text, timing, arguments) in cases {
            let mut new_task = new_task(&[text, "check"]);
            pick_alias(&mut new_task, arguments[0]);
            new_task.timing = timing;
            let request = new_task.run_request("/work").unwrap();
            assert_eq!(request.prompt, None, "{text}");
            assert_eq!(request.arguments, arguments, "{text}");
        }
        let mut unclosed = new_task(&["impl don't"]);
        pick_alias(&mut unclosed, "impl");
        assert!(unclosed.run_request("/work").is_err());
    }

    fn pick_model(new_task: &mut NewTask, slug: &str) {
        new_task.open_model_picker();
        new_task.model_picker.as_mut().unwrap().query.text = slug.to_string();
        new_task.pick_model(0);
    }

    fn pick_effort(new_task: &mut NewTask, id: &str) {
        let index =
            (new_task.agent_controls().effort_levels.iter()).position(|level| level.id == id);
        new_task.pick_effort(index.unwrap());
    }

    fn pick_backend(new_task: &mut NewTask, backend: &str) {
        let index = BACKENDS.iter().position(|name| *name == backend);
        new_task.pick_backend(index.unwrap());
    }

    fn queued_arguments(new_task: &NewTask) -> String {
        new_task.run_request("/work").unwrap().arguments.join(" ")
    }

    #[test]
    fn picked_backend_model_and_effort_are_queued_as_that_backends_arguments() {
        for (backend, model, effort, arguments) in [
            (
                "claude",
                "claude-opus-5-5",
                "high",
                "--then=check --backend=claude -- --model claude-opus-5-5 --effort high",
            ),
            (
                "codex",
                "gpt-6-astra",
                "ultra",
                "--then=check --backend=codex -- --model gpt-6-astra -c model_reasoning_effort=ultra",
            ),
            (
                "t3",
                "gpt-6-astra",
                "ultra",
                "--then=check -- --provider codex --model gpt-6-astra --effort ultra",
            ),
        ] {
            let mut new_task = new_task(&["fix it", "check"]);
            pick_backend(&mut new_task, backend);
            pick_model(&mut new_task, model);
            pick_effort(&mut new_task, effort);
            assert_eq!(queued_arguments(&new_task), arguments);
        }
    }

    #[test]
    fn same_model_from_two_providers_runs_on_the_one_picked() {
        let mut new_task = new_task(&["fix it"]);
        for (index, provider) in ["claude", "antigravity"].into_iter().enumerate() {
            new_task.open_model_picker();
            new_task.model_picker.as_mut().unwrap().query.text = "opus 5.5".to_string();
            new_task.pick_model(index);
            let controls = new_task.agent_controls();
            let model = controls.model.unwrap();
            assert_eq!(
                controls.model_label(model),
                format!("Opus 5.5 ({provider})")
            );
            assert_eq!(
                queued_arguments(&new_task),
                format!("-- --provider {provider} --model claude-opus-5-5")
            );
        }
        pick_model(&mut new_task, "gemini-4-neon");
        let controls = new_task.agent_controls();
        assert_eq!(controls.model_label(controls.model.unwrap()), "Neon");
    }

    #[test]
    fn changing_the_backend_or_model_resets_what_it_does_not_offer() {
        let mut new_task = new_task(&["fix it"]);
        pick_model(&mut new_task, "claude-opus-5-5");
        pick_effort(&mut new_task, "high");
        pick_backend(&mut new_task, "claude");
        assert_eq!(
            queued_arguments(&new_task),
            "--backend=claude -- --model claude-opus-5-5 --effort high"
        );
        pick_backend(&mut new_task, "codex");
        pick_backend(&mut new_task, "t3");
        assert_eq!(queued_arguments(&new_task), "");
        pick_effort(&mut new_task, "high");
        pick_model(&mut new_task, "claude-haiku-4-5");
        assert!(!new_task.fields().contains(&Field::Effort));
        pick_model(&mut new_task, "claude-opus-5-5");
        assert_eq!(
            queued_arguments(&new_task),
            "-- --provider claude --model claude-opus-5-5"
        );
    }

    #[test]
    fn only_claudes_defaults_are_passed() {
        for (text, backend, arguments) in [
            ("fix it", "t3", ""),
            ("fix it", "codex", "--backend=codex"),
            (
                "fix it",
                "claude",
                "--backend=claude -- --model claude-opus-5-6 --effort medium",
            ),
            (
                "deep",
                "claude",
                "deep --backend=claude -- --model claude-opus-5-6",
            ),
        ] {
            let mut new_task = new_task(&[text]);
            if text == "deep" {
                pick_alias(&mut new_task, text);
            }
            pick_backend(&mut new_task, backend);
            assert_eq!(queued_arguments(&new_task), arguments);
        }
    }

    #[test]
    fn alias_locks_the_backend_model_and_effort_it_sets() {
        let mut astra = new_task(&["astra"]);
        pick_backend(&mut astra, "t3");
        pick_model(&mut astra, "claude-opus-5-5");
        pick_alias(&mut astra, "astra");
        assert_eq!(astra.agent_controls().backend, "codex");
        assert_eq!(
            astra.fields(),
            [Field::Folder, Field::Step(0), Field::Effort, Field::Timing]
        );
        pick_effort(&mut astra, "ultra");
        assert_eq!(
            queued_arguments(&astra),
            "astra -- -c model_reasoning_effort=ultra"
        );

        let mut deep = new_task(&["deep"]);
        pick_alias(&mut deep, "deep");
        pick_model(&mut deep, "claude-opus-5-5");
        assert!(!deep.fields().contains(&Field::Effort));
        assert_eq!(
            queued_arguments(&deep),
            "deep -- --provider claude --model claude-opus-5-5"
        );
    }

    #[test]
    fn alias_arguments_the_picked_backend_lacks_are_rejected() {
        for (text, backend) in [
            ("impl 1 -- --effort high", "codex"),
            ("impl 1 -- -m gpt-6-astra", "claude"),
            ("impl 1 -- -c model_reasoning_effort=high", "claude"),
        ] {
            let mut new_task = new_task(&[text]);
            pick_alias(&mut new_task, "impl");
            pick_backend(&mut new_task, backend);
            assert!(new_task.run_request("/work").is_err(), "{text}");
        }
    }

    #[test]
    fn aliases_match_only_while_the_first_word_is_edited() {
        assert_eq!(match_names(&new_task(&["im"])), ["impl", "impl-now"]);
        assert_eq!(match_names(&new_task(&["impl-"])), ["impl-now"]);
        for text in ["", "impl ", "imp the thing", "x"] {
            assert!(match_names(&new_task(&[text])).is_empty(), "{text}");
        }
        let mut new_task = new_task(&["im 12"]);
        new_task.steps[0].caret = " 12".len();
        assert_eq!(match_names(&new_task), ["impl", "impl-now"]);
        pick_alias(&mut new_task, "impl");
        assert_eq!(new_task.steps[0].text, "12");
        assert!(new_task.matches().is_empty());
        assert_eq!(new_task.expansion().unwrap().prompt, "/impl 12");
        assert!(new_task.unpick_alias());
        assert_eq!(new_task.steps[0].text, "impl 12");
        assert!(new_task.expansion().is_none());
    }

    #[test]
    fn alias_directory_replaces_the_picked_folder_until_the_alias_is_unpicked() {
        let root = std::env::temp_dir().join(format!("golem-app-alias-{}", std::process::id()));
        std::fs::create_dir_all(root.join("app")).unwrap();
        let root = root.canonicalize().unwrap();
        std::fs::write(root.join("app/notes.md"), "from app").unwrap();
        let picked = root.display().to_string();
        let nested = root.join("app").display().to_string();
        for (text, folder, is_locked, prompt) in [
            ("fixed", "/missing/work", true, "x"),
            ("nested app", &nested, false, "from app"),
            ("nested app/..", &picked, false, "notes.md"),
            ("impl 1", &picked, false, "/impl 1"),
        ] {
            let mut new_task = new_task(&[text]);
            new_task.pick_folder(picked.clone());
            pick_alias(&mut new_task, text.split(' ').next().unwrap());
            assert_eq!(new_task.effective_folder().as_deref(), Some(folder));
            assert_eq!(new_task.fields().contains(&Field::Folder), !is_locked);
            assert_eq!(new_task.expansion().unwrap().prompt, prompt);
            new_task.steps[0].caret = new_task.steps[0].text.len();
            assert!(new_task.unpick_alias());
            assert_eq!(new_task.effective_folder().as_ref(), Some(&picked));
        }
        std::fs::remove_dir_all(&root).unwrap();
    }

    #[test]
    fn folder_times_keep_the_latest_use_without_those_setup_scripts_chose() {
        let task = |cwd: &str, started_at: &str, after: Option<&str>, setup_complete: bool| Task {
            cwd: cwd.to_string(),
            started_at: Some(started_at.to_string()),
            after: after.map(str::to_string),
            setup_complete,
            ..Task::default()
        };
        let tasks = Tasks::from([
            ("a".into(), task("/a", "1970-01-01T00:00:03Z", None, false)),
            ("a2".into(), task("/a", "1970-01-01T00:00:01Z", None, false)),
            ("s".into(), task("/s", "1970-01-01T00:00:05Z", None, true)),
            (
                "s-2".into(),
                task("/s", "1970-01-01T00:00:06Z", Some("s"), false),
            ),
        ]);
        assert_eq!(task_folder_times(&tasks), folder_times(&[("/a", 3.0)]));
    }

    fn folder_times(folders: &[(&str, f64)]) -> FolderTimes {
        (folders.iter())
            .map(|(folder, time)| (folder.to_string(), *time))
            .collect()
    }

    fn highlighted_folder(new_task: &NewTask) -> Option<&str> {
        let index = new_task.folder_picker.as_ref().unwrap().index;
        new_task.folder_matches().get(index).copied()
    }

    #[test]
    fn folder_picker_highlights_the_selected_tasks_folder_when_listed() {
        let mut new_task = new_task(&[""]);
        new_task.open_folder_picker(None);
        assert_eq!(highlighted_folder(&new_task), None);
        new_task.folder_times = folder_times(&[("/old", 1.0), ("/new", 2.0)]);
        for (selected, expected) in [("/old", "/old"), ("/missing", "/new")] {
            new_task.open_folder_picker(Some(selected));
            assert_eq!(highlighted_folder(&new_task), Some(expected));
        }
    }

    #[test]
    fn folder_search_covers_every_folder_and_lists_name_matches_first() {
        let mut new_task = new_task(&[""]);
        new_task.folder_times = (0..20)
            .map(|n| (format!("/src/{n}"), f64::from(n)))
            .collect();
        let older = folder_times(&[("/golem/worktrees/a1", -1.0), ("/src/Golem", -2.0)]);
        new_task.folder_times.extend(older);
        new_task.open_folder_picker(None);
        let recent = new_task.folder_matches();
        assert_eq!((recent.len(), recent[0]), (RECENT_FOLDER_LIMIT, "/src/19"));
        new_task.pick_folder("/src/0".to_string());
        new_task.open_folder_picker(Some("/src/0"));
        assert_eq!(highlighted_folder(&new_task), Some("/src/0"));
        new_task.folder_picker.as_mut().unwrap().query.text = "golem".to_string();
        assert_eq!(
            new_task.folder_matches(),
            ["/src/Golem", "/golem/worktrees/a1"]
        );
    }

    #[test]
    fn folders_added_late_keep_the_highlighted_row() {
        let added = std::env::temp_dir().display().to_string();
        for (listed, index, expected) in [
            (&[("/", 1.0)][..], 0, Some("/")),
            (&[("/", 1.0)], 1, None),
            (&[], 0, Some(added.as_str())),
        ] {
            let mut new_task = new_task(&[""]);
            new_task.folder_times = folder_times(listed);
            new_task.open_folder_picker(None);
            new_task.folder_picker.as_mut().unwrap().index = index;
            new_task.add_folders(folder_times(&[(&added, 2.0)]));
            assert_eq!(highlighted_folder(&new_task), expected);
        }
    }

    #[test]
    fn git_worktrees_and_missing_folders_are_not_listed() {
        let root = std::env::temp_dir().join(format!("golem-app-folders-{}", std::process::id()));
        let [submodule, worktree] = ["modules", "worktrees"].map(|kind| {
            let folder = root.join(kind);
            std::fs::create_dir_all(folder.join("app")).unwrap();
            std::fs::write(
                folder.join(".git"),
                format!("gitdir: /repo/.git/{kind}/a\n"),
            )
            .unwrap();
            folder.display().to_string()
        });
        let mut new_task = new_task(&[""]);
        new_task.add_folders(folder_times(&[
            (&submodule, 1.0),
            (&worktree, 1.0),
            (&format!("{worktree}/app"), 1.0),
            ("/missing", 1.0),
        ]));
        std::fs::remove_dir_all(&root).unwrap();
        assert_eq!(new_task.folder_matches(), [submodule.as_str()]);
    }
}
