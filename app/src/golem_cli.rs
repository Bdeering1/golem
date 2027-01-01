//! Runs `golem` the way the TUI does, from a GUI app that starts without the shell's PATH.

use std::collections::HashMap;
use std::io::Write;
use std::path::PathBuf;
use std::process::{Command, Stdio};
use std::sync::LazyLock;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, Instant};

use regex::Regex;
use serde::Deserialize;

use crate::board;
use crate::ledger;
use crate::new_task::{FolderTimes, RunRequest};

const GOLEM_PREFIX: &str = "golem: ";
const ENVIRONMENT_MARKER: &str = "__golem_app__";
const DEFAULT_TERMINAL: &str = "Terminal";
const CONFIG_FILE_NAME: &str = "app.toml";
const INTERRUPTED_EXIT_STATUS: i32 = 130;
const SHELL_TIMEOUT: Duration = Duration::from_secs(10);
const SHELL_POLL_INTERVAL: Duration = Duration::from_millis(50);
const T3_PROTOCOL_HEADER: &str = "x-t3-orchestration-protocol: 2";
const T3_REQUEST_TIMEOUT_SECONDS: &str = "5";
const FALLBACK_DIRECTORIES: [&str; 3] = [".local/bin", "/opt/homebrew/bin", "/usr/local/bin"];

static RUN_COUNTER: AtomicU64 = AtomicU64::new(0);
/// The ID of the task `golem run` queued, which it reports before the steps that follow it.
static QUEUED_TASK_PATTERN: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?m)^golem: (?:(?:queued|scheduled) (\S+)|(\S+) will run after )")
        .expect("pattern is valid")
});

#[derive(Default, Deserialize)]
#[serde(default)]
struct Config {
    terminal: Option<String>,
}

#[derive(Deserialize)]
struct T3Runtime {
    origin: String,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct T3Project {
    id: String,
    workspace_root: String,
    created_at: String,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct T3Thread {
    project_id: Option<String>,
    created_at: String,
    latest_user_message_at: Option<String>,
}

#[derive(Deserialize)]
struct T3Shell {
    projects: Vec<T3Project>,
    threads: Vec<T3Thread>,
}

impl T3Shell {
    /// Each project's folder with its latest message's time, or when the project was added.
    fn folder_times(self) -> FolderTimes {
        let mut project_times: HashMap<String, f64> = HashMap::new();
        for thread in self.threads {
            let time = thread.latest_user_message_at.unwrap_or(thread.created_at);
            let latest = (project_times.entry(thread.project_id.unwrap_or_default())).or_default();
            *latest = latest.max(board::timestamp_seconds(Some(&time)));
        }
        (self.projects.into_iter())
            .map(|project| {
                let added_at = board::timestamp_seconds(Some(&project.created_at));
                let used_at = project_times.get(&project.id).copied();
                (project.workspace_root, used_at.unwrap_or(added_at))
            })
            .collect()
    }
}

#[derive(Clone, Debug)]
pub struct Golem {
    /// Absolute path to the golem executable, if one was found.
    pub executable: Option<PathBuf>,
    pub path_variable: String,
    pub terminal_app: String,
    pub settings_path: PathBuf,
    /// Why `app.toml` was ignored, if it couldn't be parsed.
    pub config_error: Option<String>,
}

pub struct CommandOutcome {
    pub is_success: bool,
    /// The first line golem printed, without its `golem: ` prefix.
    pub message: String,
}

fn login_shell() -> String {
    std::env::var("SHELL")
        .ok()
        .filter(|shell| !shell.is_empty())
        .unwrap_or_else(|| "/bin/zsh".to_string())
}

pub fn config_directory() -> PathBuf {
    let base = std::env::var_os("XDG_CONFIG_HOME")
        .map(PathBuf::from)
        .filter(|path| path.is_absolute())
        .unwrap_or_else(|| ledger::home_directory().join(".config"));
    base.join("golem")
}

pub fn t3_home() -> PathBuf {
    std::env::var_os("T3CODE_HOME")
        .map(PathBuf::from)
        .unwrap_or_else(|| ledger::home_directory().join(".t3"))
}

/// Where golem's codex tasks read their config.
pub fn codex_home() -> PathBuf {
    ledger::load_agent_environment(&ledger::settings_path())
        .remove("CODEX_HOME")
        .map_or_else(|| ledger::home_directory().join(".codex"), PathBuf::from)
}

/// The terminal app for pickups, and why the config was ignored if it couldn't be parsed.
fn configured_terminal() -> (String, Option<String>) {
    let text =
        std::fs::read_to_string(config_directory().join(CONFIG_FILE_NAME)).unwrap_or_default();
    match toml::from_str::<Config>(&text) {
        Ok(config) => (
            config
                .terminal
                .unwrap_or_else(|| DEFAULT_TERMINAL.to_string()),
            None,
        ),
        Err(error) => (
            DEFAULT_TERMINAL.to_string(),
            Some(format!(
                "Can't read {CONFIG_FILE_NAME}, using {DEFAULT_TERMINAL}: {}",
                error.message()
            )),
        ),
    }
}

fn scratch_output_path() -> PathBuf {
    let run_id = RUN_COUNTER.fetch_add(1, Ordering::Relaxed);
    std::env::temp_dir().join(format!("golem-app-{}-{run_id}.log", std::process::id()))
}

/// Asks the login shell for PATH and golem's location, since launchd gives apps neither.
/// Gives up after `timeout`, so startup files that hang can't leave the app without golem.
fn shell_environment(shell: &str, timeout: Duration) -> Option<(String, String)> {
    let script =
        format!("printf '\\n{ENVIRONMENT_MARKER}%s\\n%s\\n' \"$PATH\" \"$(command -v golem)\"");
    // A file, not a pipe: a job the startup files leave running would hold a pipe open.
    let output_path = scratch_output_path();
    let output = (|| {
        let mut child = Command::new(shell)
            .args(["-lic", &script])
            .stdin(Stdio::null())
            .stdout(std::fs::File::create(&output_path).ok()?)
            .stderr(Stdio::null())
            .spawn()
            .ok()?;
        let deadline = Instant::now() + timeout;
        while child.try_wait().ok()?.is_none() {
            if Instant::now() >= deadline {
                let _ = child.kill();
                let _ = child.wait();
                return None;
            }
            std::thread::sleep(SHELL_POLL_INTERVAL);
        }
        std::fs::read(&output_path).ok()
    })();
    let _ = std::fs::remove_file(&output_path);
    let output = output?;
    let text = String::from_utf8_lossy(&output);
    let (_, marked) = text.rsplit_once(ENVIRONMENT_MARKER)?;
    let mut lines = marked.lines();
    let path_variable = lines.next()?.to_string();
    let executable = lines.next().unwrap_or("").to_string();
    Some((path_variable, executable))
}

fn fallback_executable(path_variable: &str) -> Option<PathBuf> {
    let home = ledger::home_directory();
    path_variable
        .split(':')
        .map(PathBuf::from)
        .chain(
            FALLBACK_DIRECTORIES
                .iter()
                .map(|directory| home.join(directory)),
        )
        .map(|directory| directory.join("golem"))
        .find(|candidate| candidate.is_file())
}

fn shell_quoted(text: &str) -> String {
    format!("'{}'", text.replace('\'', "'\\''"))
}

fn applescript_quoted(text: &str) -> String {
    format!("\"{}\"", text.replace('\\', "\\\\").replace('"', "\\\""))
}

/// A POSIX shell script that runs `golem pickup` and keeps a failed run's message on screen.
fn pickup_script(executable: &str, path_variable: &str, task_id: &str) -> String {
    format!(
        "PATH={path}; export PATH; {golem} pickup {id}; status=$?; \
         if [ $status -ne 0 ] && [ $status -ne {INTERRUPTED_EXIT_STATUS} ]; then \
         printf 'golem: press Enter to close\\n'; read _; fi",
        path = shell_quoted(path_variable),
        golem = shell_quoted(executable),
        id = shell_quoted(task_id),
    )
}

pub fn first_message(output: &str) -> String {
    let output = output.trim();
    // golem prints its usage before the error when it can't parse the arguments.
    let usage_error = (output.starts_with("usage: "))
        .then(|| output.lines().find_map(|line| line.split_once(": error: ")))
        .flatten()
        .map(|(_, error)| error);
    let line = usage_error.unwrap_or(output.lines().next().unwrap_or(""));
    let message = line.strip_prefix(GOLEM_PREFIX).unwrap_or(line);
    let mut chars = message.chars();
    chars.next().map_or_else(String::new, |first| {
        first.to_uppercase().chain(chars).collect()
    })
}

impl Golem {
    pub fn discover() -> Golem {
        let inherited_path = std::env::var("PATH").unwrap_or_default();
        let shell_environment = shell_environment(&login_shell(), SHELL_TIMEOUT);
        let (path_variable, reported) = shell_environment.unwrap_or_else(|| {
            let home = ledger::home_directory();
            let path_variable = FALLBACK_DIRECTORIES
                .iter()
                .map(|directory| home.join(directory).display().to_string())
                .chain([inherited_path])
                .collect::<Vec<_>>()
                .join(":");
            (path_variable, String::new())
        });
        let executable = Some(PathBuf::from(&reported))
            .filter(|path| path.is_absolute() && path.is_file())
            .or_else(|| fallback_executable(&path_variable));
        let (terminal_app, config_error) = configured_terminal();
        Golem {
            executable,
            path_variable,
            terminal_app,
            settings_path: ledger::settings_path(),
            config_error,
        }
    }

    fn missing_outcome() -> CommandOutcome {
        CommandOutcome {
            is_success: false,
            message: "Can't find golem on PATH".to_string(),
        }
    }

    /// Runs `golem <arguments>` to completion and returns whether it succeeded and its output.
    fn output(&self, arguments: &[&str]) -> Result<(bool, String), CommandOutcome> {
        let Some(executable) = &self.executable else {
            return Err(Golem::missing_outcome());
        };
        // Files, not pipes: an older installed golem lets its executor inherit them and outlive it.
        let output_path = scratch_output_path();
        let result = (|| {
            let output_file = std::fs::File::create(&output_path)?;
            let status = Command::new(executable)
                .args(arguments)
                // golem saves these with each task it queues, and launchd gives apps none of them.
                .envs(ledger::load_agent_environment(&self.settings_path))
                .env("PATH", &self.path_variable)
                .stdin(Stdio::null())
                .stdout(output_file.try_clone()?)
                .stderr(output_file)
                .status()?;
            Ok::<_, std::io::Error>((
                status,
                std::fs::read_to_string(&output_path).unwrap_or_default(),
            ))
        })();
        let _ = std::fs::remove_file(&output_path);
        match result {
            Ok((status, text)) => Ok((status.success(), text)),
            Err(error) => Err(CommandOutcome {
                is_success: false,
                message: error.to_string(),
            }),
        }
    }

    /// Runs `golem <arguments> <task_id>` to completion and reports its first line of output.
    pub fn run(&self, arguments: &[&str], task_id: &str) -> CommandOutcome {
        match self.output(&[arguments, &[task_id]].concat()) {
            Ok((is_success, text)) => CommandOutcome {
                is_success,
                message: first_message(&text),
            },
            Err(outcome) => outcome,
        }
    }

    /// Queues a task and returns its ID, or golem's message when it doesn't queue one.
    pub fn queue(&self, request: &RunRequest) -> Result<String, String> {
        let mut arguments = vec!["-C", &request.folder];
        // A file, not an argument: golem would read a prompt that starts with "-" as an option.
        let prompt_path = scratch_output_path();
        let prompt_path_text = prompt_path.to_string_lossy();
        if let Some(prompt) = &request.prompt {
            std::fs::write(&prompt_path, prompt).map_err(|error| error.to_string())?;
            arguments.extend(["run", "--file", &prompt_path_text]);
        }
        arguments.extend(request.arguments.iter().map(String::as_str));
        let result = self.output(&arguments);
        let _ = std::fs::remove_file(&prompt_path);
        let (is_success, text) = result.map_err(|outcome| outcome.message)?;
        (QUEUED_TASK_PATTERN.captures(&text))
            .filter(|_| is_success)
            .and_then(|captures| captures.get(1).or(captures.get(2)))
            .map(|task_id| task_id.as_str().to_string())
            .ok_or_else(|| first_message(&text))
    }

    /// The folders of T3 Code's projects, or `None` when T3 Code can't be asked.
    pub fn t3_folder_times(&self) -> Option<FolderTimes> {
        let t3_home = t3_home();
        let runtime_path = t3_home.join("userdata").join("server-runtime.json");
        let runtime: T3Runtime =
            serde_json::from_str(&std::fs::read_to_string(runtime_path).ok()?).ok()?;
        let token = Command::new(t3_home.join("bin").join("t3"))
            .args(["auth", "session", "issue", "--token-only", "--ttl", "5m"])
            .env("PATH", &self.path_variable)
            .stdin(Stdio::null())
            .output()
            .ok()
            .filter(|output| output.status.success())?;
        // The token goes through stdin, since other processes can read arguments.
        let mut request = Command::new("curl")
            .args(["--silent", "--fail", "--header", "@-"])
            .args(["--header", T3_PROTOCOL_HEADER, "--max-time"])
            .arg(T3_REQUEST_TIMEOUT_SECONDS)
            .arg(format!("{}/api/orchestration/shell", runtime.origin))
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .ok()?;
        let token = String::from_utf8_lossy(&token.stdout).trim().to_string();
        writeln!(request.stdin.take()?, "Authorization: Bearer {token}").ok()?;
        let response = request.wait_with_output().ok()?;
        let shell: T3Shell = serde_json::from_slice(&response.stdout).ok()?;
        Some(shell.folder_times())
    }

    /// Opens a terminal window that runs `golem pickup <task_id>` and waits for Enter if it fails.
    pub fn pickup_in_terminal(&self, task_id: &str) -> CommandOutcome {
        let Some(executable) = &self.executable else {
            return Golem::missing_outcome();
        };
        let script = pickup_script(&executable.to_string_lossy(), &self.path_variable, task_id);
        let result = if self.terminal_app == DEFAULT_TERMINAL {
            let command = format!("/bin/sh -c {}", shell_quoted(&script));
            let apple_script = format!(
                "tell application \"Terminal\"\n activate\n do script {}\nend tell",
                applescript_quoted(&command)
            );
            Command::new("osascript")
                .args(["-e", &apple_script])
                .output()
        } else {
            Command::new("open")
                .args([
                    "-na",
                    &self.terminal_app,
                    "--args",
                    "-e",
                    "/bin/sh",
                    "-c",
                    &script,
                ])
                .output()
        };
        match result {
            Ok(output) if output.status.success() => CommandOutcome {
                is_success: true,
                message: String::new(),
            },
            Ok(output) => CommandOutcome {
                is_success: false,
                message: first_message(&String::from_utf8_lossy(&output.stderr)),
            },
            Err(error) => CommandOutcome {
                is_success: false,
                message: error.to_string(),
            },
        }
    }
}

pub fn open_url(url: &str) -> CommandOutcome {
    match Command::new("open").arg(url).output() {
        Ok(output) => CommandOutcome {
            is_success: output.status.success(),
            message: first_message(&String::from_utf8_lossy(&output.stderr)),
        },
        Err(error) => CommandOutcome {
            is_success: false,
            message: error.to_string(),
        },
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::board::Action;

    fn executable_script(directory: &std::path::Path, name: &str, text: &str) -> PathBuf {
        std::fs::create_dir_all(directory).unwrap();
        let path = directory.join(name);
        std::fs::write(&path, text).unwrap();
        Command::new("chmod").arg("+x").arg(&path).status().unwrap();
        path
    }

    #[test]
    fn t3_folders_are_timed_by_their_latest_message_or_when_they_were_added() {
        let shell: T3Shell = serde_json::from_str(
            r#"{"projects": [
                {"id": "a", "workspaceRoot": "/a", "createdAt": "1970-01-01T00:00:01Z"},
                {"id": "b", "workspaceRoot": "/b", "createdAt": "1970-01-01T00:00:02Z"}
            ], "threads": [
                {"projectId": "a", "createdAt": "1970-01-01T00:00:03Z",
                 "latestUserMessageAt": "1970-01-01T00:00:05Z"},
                {"projectId": "a", "createdAt": "1970-01-01T00:00:04Z",
                 "latestUserMessageAt": null},
                {"projectId": null, "createdAt": "1970-01-01T00:00:09Z"}
            ]}"#,
        )
        .unwrap();
        let expected = FolderTimes::from([("/a".to_string(), 5.0), ("/b".to_string(), 2.0)]);
        assert_eq!(shell.folder_times(), expected);
    }

    #[test]
    fn shell_environment_survives_hung_and_lingering_startup_files() {
        let directory =
            std::env::temp_dir().join(format!("golem-app-shell-{}", std::process::id()));
        let hung = executable_script(&directory, "hung", "#!/bin/sh\nexec sleep 30\n");
        let lingering = executable_script(
            &directory,
            "lingering",
            "#!/bin/sh\nsleep 30 &\nexec /bin/sh -c \"$2\"\n",
        );
        let started = Instant::now();
        let hung_result = shell_environment(&hung.to_string_lossy(), Duration::from_millis(200));
        let lingering_result =
            shell_environment(&lingering.to_string_lossy(), Duration::from_secs(20));
        std::fs::remove_dir_all(&directory).unwrap();
        assert_eq!(hung_result, None);
        assert!(lingering_result.is_some_and(|(path_variable, _)| !path_variable.is_empty()));
        assert!(started.elapsed() < Duration::from_secs(20));
    }

    #[test]
    fn pickup_script_runs_golem_with_the_task_id() {
        let directory = std::env::temp_dir().join(format!("golem-app-test-{}", std::process::id()));
        let fake_golem = executable_script(&directory, "golem's", "#!/bin/sh\necho \"$@\"\n");
        let script = pickup_script(&fake_golem.to_string_lossy(), "/usr/bin:/bin", "a1 b");
        let output = Command::new("/bin/sh")
            .args(["-c", &script])
            .output()
            .unwrap();
        std::fs::remove_dir_all(&directory).unwrap();
        assert_eq!(String::from_utf8_lossy(&output.stdout), "pickup a1 b\n");
    }

    fn golem_running(directory: &std::path::Path, script: &str) -> Golem {
        Golem {
            executable: Some(executable_script(directory, "golem", script)),
            path_variable: "/usr/bin:/bin".to_string(),
            terminal_app: DEFAULT_TERMINAL.to_string(),
            settings_path: directory.join("settings.json"),
            config_error: None,
        }
    }

    #[test]
    fn retry_runs_the_task_now() {
        let directory =
            std::env::temp_dir().join(format!("golem-app-retry-{}", std::process::id()));
        let arguments_path = directory.join("arguments");
        let golem = golem_running(
            &directory,
            &format!("#!/bin/sh\necho \"$@\" > '{}'\n", arguments_path.display()),
        );
        golem.run(Action::Retry.command(), "a1b");
        let arguments = std::fs::read_to_string(&arguments_path);
        std::fs::remove_dir_all(&directory).unwrap();
        assert_eq!(arguments.unwrap(), "retry --now a1b\n");
    }

    #[test]
    fn queue_passes_the_prompt_unchanged_and_returns_the_first_tasks_id() {
        let directory =
            std::env::temp_dir().join(format!("golem-app-queue-{}", std::process::id()));
        let log_path = directory.join("log");
        let golem = golem_running(
            &directory,
            &format!(
                "#!/bin/sh\n{{ echo \"$1 $2 $3 $4\"; cat \"$5\"; shift 5; echo \"|$*\"; }} > '{}'\n\
                 echo 'golem: queued wor1'\necho 'golem: wor1-2 will run after wor1'\n",
                log_path.display()
            ),
        );
        let task_id = golem.queue(&RunRequest {
            folder: "/work".to_string(),
            prompt: Some("- fix \"it\"\ndon't".to_string()),
            arguments: vec!["--then=check it".to_string()],
        });
        let log = std::fs::read_to_string(&log_path);
        std::fs::remove_dir_all(&directory).unwrap();
        assert_eq!(task_id, Ok("wor1".to_string()));
        assert_eq!(
            log.unwrap(),
            "-C /work run --file\n- fix \"it\"\ndon't|--then=check it\n"
        );
    }

    #[test]
    fn golem_gets_the_saved_environment_but_the_apps_path() {
        let directory =
            std::env::temp_dir().join(format!("golem-app-environment-{}", std::process::id()));
        let golem = golem_running(&directory, "#!/bin/sh\necho \"$CODEX_HOME $PATH\"\n");
        let settings = r#"{"agent_environment": {"CODEX_HOME": "/codex", "PATH": "/saved"}}"#;
        std::fs::write(&golem.settings_path, settings).unwrap();
        let outcome = golem.run(&[], "a1b");
        std::fs::remove_dir_all(&directory).unwrap();
        assert_eq!(outcome.message, "/codex /usr/bin:/bin");
    }

    #[test]
    fn queue_returns_golems_message_when_it_queues_nothing() {
        let directory =
            std::env::temp_dir().join(format!("golem-app-reject-{}", std::process::id()));
        let request = RunRequest {
            folder: "/work".to_string(),
            prompt: None,
            arguments: vec!["impl".to_string()],
        };
        let cases = [
            (
                "echo 'golem: alias impl needs 1 arguments, got 0' >&2; exit 1",
                "Alias impl needs 1 arguments, got 0",
            ),
            (
                "echo 'usage: golem run [-h]' >&2; \
                 echo 'golem run: error: unrecognized arguments: --x' >&2; exit 2",
                "Unrecognized arguments: --x",
            ),
        ];
        for (script, message) in cases {
            let golem = golem_running(&directory, &format!("#!/bin/sh\n{script}\n"));
            assert_eq!(golem.queue(&request), Err(message.to_string()));
        }
        std::fs::remove_dir_all(&directory).unwrap();
    }
}
