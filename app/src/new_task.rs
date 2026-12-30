//! The new task prompt's contents: its steps, folder and timing, and the golem run they make.

use std::collections::HashMap;
use std::path::Path;

use crate::alias::{self, Alias, AliasTiming, Expansion, GolemConfig};
use crate::board;
use crate::ledger::Tasks;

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
pub struct FolderPicker {
    pub query: TextInput,
    /// The highlighted row: a matching folder, or after them the row for the folder dialog.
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
    pub folders: Vec<String>,
    /// `None` until one is picked.
    pub folder: Option<String>,
    pub folder_picker: Option<FolderPicker>,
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

/// The folders tasks were queued in, most recently used first.
pub fn task_folders(tasks: &Tasks) -> Vec<String> {
    let mut used_at: HashMap<&str, f64> = HashMap::new();
    for (task_id, task) in tasks {
        if is_folder_from_setup(tasks, task_id) {
            continue;
        }
        let time = task.started_at.as_deref().or(task.due_at.as_deref());
        let latest = used_at.entry(&task.cwd).or_default();
        *latest = latest.max(board::timestamp_seconds(time));
    }
    let mut folders: Vec<(&str, f64)> = used_at.into_iter().collect();
    folders.sort_by(|(folder, time), (other, other_time)| {
        other_time.total_cmp(time).then_with(|| folder.cmp(other))
    });
    (folders.into_iter())
        .map(|(folder, _)| folder.to_string())
        .collect()
}

/// Whether the folder is a git worktree added to another checkout. A submodule's `.git` is a file
/// too, but it points elsewhere.
fn is_linked_worktree(folder: &Path) -> bool {
    std::fs::read_to_string(folder.join(".git")).is_ok_and(|text| text.contains("/worktrees/"))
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
    /// Starts with the folder picker open. `folders` that no longer exist and git worktrees
    /// are left out.
    pub fn new(
        id: u64,
        config: GolemConfig,
        folders: Vec<String>,
        selected_folder: Option<&str>,
    ) -> NewTask {
        let mut new_task = NewTask {
            id,
            config,
            alias: None,
            steps: vec![TextInput::default()],
            field: Field::Step(0),
            folders: Vec::new(),
            folder: None,
            folder_picker: None,
            timing: Timing::Now,
            time: TextInput::default(),
            match_index: 0,
            is_queuing: false,
            is_choosing_folder: false,
        };
        new_task.add_folders(folders);
        new_task.open_folder_picker(selected_folder);
        new_task
    }

    pub fn is_blank(&self) -> bool {
        self.alias.is_none() && self.steps.iter().all(TextInput::is_blank)
    }

    // ---- folders ----------------------------------------------------------------------------

    /// Lists more folders, keeping the picker's highlighted row highlighted.
    pub fn add_folders(&mut self, folders: Vec<String>) {
        let index = self.folder_picker.as_ref().map(|picker| picker.index);
        let previous: Vec<String> = (self.folder_matches().into_iter())
            .map(str::to_string)
            .collect();
        for folder in folders {
            let path = Path::new(&folder);
            if !self.folders.contains(&folder) && path.is_dir() && !is_linked_worktree(path) {
                self.folders.push(folder);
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

    pub fn pick_folder(&mut self, folder: String) {
        if !self.folders.contains(&folder) {
            self.folders.insert(0, folder.clone());
        }
        self.folder = Some(folder);
        self.close_folder_picker();
    }

    /// Opens the picker with `highlighted` highlighted if it's listed, or else the first folder.
    pub fn open_folder_picker(&mut self, highlighted: Option<&str>) {
        let index = (self.folders.iter()).position(|folder| Some(folder.as_str()) == highlighted);
        self.folder_picker = Some(FolderPicker {
            index: index.unwrap_or(0),
            ..FolderPicker::default()
        });
    }

    pub fn close_folder_picker(&mut self) {
        self.folder_picker = None;
        self.field = Field::Step(0);
    }

    /// The folders whose path contains the picker's search, those whose name does first.
    pub fn folder_matches(&self) -> Vec<&str> {
        let query = self.folder_picker.as_ref().map(|picker| &picker.query.text);
        let query = query.map_or(String::new(), |query| query.trim().to_lowercase());
        let is_match = |text: String| text.to_lowercase().contains(&query);
        let mut matches: Vec<&str> = (self.folders.iter().map(String::as_str))
            .filter(|folder| is_match(board::display_directory(folder)))
            .collect();
        matches.sort_by_key(|folder| !is_match(folder_text(folder).0));
        matches
    }

    pub fn move_folder_highlight(&mut self, delta: isize) {
        let row_count = self.folder_matches().len() + 1;
        if let Some(picker) = self.folder_picker.as_mut() {
            picker.index = wrapped_index(picker.index, delta, row_count);
        }
    }

    // ---- fields -----------------------------------------------------------------------------

    /// The folder comes first, so Shift-Tab from the prompt reaches it.
    fn fields(&self) -> Vec<Field> {
        let steps = (0..self.steps.len()).map(Field::Step);
        let timing = (self.locked_timing().is_none()).then_some(Field::Timing);
        [Field::Folder]
            .into_iter()
            .chain(steps)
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
        if let Some(picker) = &self.folder_picker {
            return Some(&picker.query);
        }
        match self.field {
            Field::Step(index) => self.steps.get(index),
            Field::Timing if self.timing == Timing::At => Some(&self.time),
            Field::Folder | Field::Timing => None,
        }
    }

    pub fn input_mut(&mut self) -> Option<&mut TextInput> {
        if let Some(picker) = &mut self.folder_picker {
            return Some(&mut picker.query);
        }
        match self.field {
            Field::Step(index) => self.steps.get_mut(index),
            Field::Timing if self.timing == Timing::At => Some(&mut self.time),
            Field::Folder | Field::Timing => None,
        }
    }

    /// Adds a step after the one being edited, or else after the last.
    pub fn add_step(&mut self) {
        let index = match self.field {
            Field::Step(index) => index + 1,
            Field::Folder | Field::Timing => self.steps.len(),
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
        let (arguments, _) = alias::split_agent_arguments(&words);
        Some(alias.expand(arguments, self.folder.as_deref().map(Path::new)))
    }

    /// The timing the alias sets, which the timing control can't change.
    pub fn locked_timing(&self) -> Option<AliasTiming> {
        self.expansion()?.timing
    }

    // ---- queuing ----------------------------------------------------------------------------

    /// The golem run for this task in `folder`, or why it can't be made.
    pub fn run_request(&self, folder: &str) -> Result<RunRequest, String> {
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
        let folder = folder.to_string();
        let text = &self.steps[0].text;
        let Some(alias) = &self.alias else {
            return Ok(RunRequest {
                folder,
                prompt: Some(text.clone()),
                arguments: options,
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
        if !agent_arguments.is_empty() {
            arguments.push(alias::AGENT_ARGUMENTS_SEPARATOR.to_string());
            arguments.extend(agent_arguments.iter().cloned());
        }
        Ok(RunRequest {
            folder,
            prompt: None,
            arguments,
        })
    }
}

pub fn wrapped_index(index: usize, delta: isize, count: usize) -> usize {
    (index as isize + delta).rem_euclid(count as isize) as usize
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ledger::Task;

    const ALIASES: &str = "[aliases]\nimpl = 'run \"/impl {1}\" --then /review'\n\
        impl-now = 'run \"/impl {1}\" --now'\n";

    fn new_task(steps: &[&str]) -> NewTask {
        let mut new_task = NewTask::new(1, alias::parse_config(ALIASES), Vec::new(), None);
        new_task.close_folder_picker();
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
    fn folders_are_recent_first_without_those_setup_scripts_chose() {
        let task = |cwd: &str, started_at: &str, after: Option<&str>, setup_complete: bool| Task {
            cwd: cwd.to_string(),
            started_at: Some(started_at.to_string()),
            after: after.map(str::to_string),
            setup_complete,
            ..Task::default()
        };
        let tasks = Tasks::from([
            (
                "a".into(),
                task("/a", "2026-12-03T10:00:00+00:00", None, false),
            ),
            (
                "b".into(),
                task("/b", "2026-12-01T10:00:00+00:00", None, false),
            ),
            (
                "b2".into(),
                task("/b", "2026-12-04T10:00:00+00:00", None, false),
            ),
            (
                "s".into(),
                task("/s", "2026-12-05T10:00:00+00:00", None, true),
            ),
            (
                "s-2".into(),
                task("/s", "2026-12-05T11:00:00+00:00", Some("s"), false),
            ),
        ]);
        assert_eq!(task_folders(&tasks), ["/b", "/a"]);
    }

    #[test]
    fn folder_picker_highlights_the_selected_tasks_folder_when_listed() {
        let existing = [std::env::temp_dir(), "/".into()].map(|path| path.display().to_string());
        let [first, second] = existing.clone();
        let folders = vec!["/missing-folder".to_string(), first.clone(), second.clone()];
        let highlighted = |folders: &[String], selected: Option<&str>| {
            let new_task = NewTask::new(1, GolemConfig::default(), folders.to_vec(), selected);
            let index = new_task.folder_picker.as_ref().unwrap().index;
            new_task
                .folder_matches()
                .get(index)
                .map(|folder| folder.to_string())
        };
        assert_eq!(highlighted(&folders, Some(&second)), Some(second.clone()));
        assert_eq!(highlighted(&folders, Some("/missing-folder")), Some(first));
        assert_eq!(highlighted(&[], None), None);
    }

    #[test]
    fn folder_search_lists_name_matches_before_path_matches() {
        let mut new_task = new_task(&[""]);
        new_task.folders = ["/src/golem/worktrees/a1", "/src/Golem", "/src/jscout"]
            .map(String::from)
            .to_vec();
        new_task.open_folder_picker(None);
        new_task.folder_picker.as_mut().unwrap().query.text = "golem".to_string();
        assert_eq!(
            new_task.folder_matches(),
            ["/src/Golem", "/src/golem/worktrees/a1"]
        );
    }

    #[test]
    fn folders_added_late_keep_the_highlighted_row() {
        let [first, second] =
            [std::env::temp_dir(), "/".into()].map(|path| path.display().to_string());
        for (listed, index, expected) in [
            (vec![second.clone()], 0, Some(second.as_str())),
            (vec![second.clone()], 1, None),
            (vec![], 0, Some(first.as_str())),
        ] {
            let mut new_task = new_task(&[""]);
            new_task.folders = listed;
            new_task.open_folder_picker(None);
            let picker = new_task.folder_picker.as_mut().unwrap();
            picker.query.text = "/".to_string();
            picker.index = index;
            new_task.add_folders(vec![first.clone()]);
            let index = new_task.folder_picker.as_ref().unwrap().index;
            assert_eq!(new_task.folder_matches().get(index).copied(), expected);
        }
    }

    #[test]
    fn git_worktrees_are_not_listed() {
        let root = std::env::temp_dir().join(format!("golem-app-folders-{}", std::process::id()));
        let folders = [("submodule", "modules"), ("worktree", "worktrees")].map(|(name, kind)| {
            let folder = root.join(name);
            std::fs::create_dir_all(&folder).unwrap();
            let link = format!("gitdir: /repo/.git/{kind}/{name}\n");
            std::fs::write(folder.join(".git"), link).unwrap();
            folder.display().to_string()
        });
        let new_task = NewTask::new(1, GolemConfig::default(), folders.to_vec(), None);
        std::fs::remove_dir_all(&root).unwrap();
        assert_eq!(new_task.folders, folders[..1]);
    }
}
