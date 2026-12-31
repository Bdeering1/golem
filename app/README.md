# golem app

A native macOS menu bar version of `golem board`. It reads golem's `tasks.json` and progress
logs, runs `golem <action> <id>` for actions and `golem run` for new tasks, so it needs no
changes to golem itself.

Install the app from the release matching your golem version, and run this again after
upgrading golem:

```sh
golem app install
```

To build from source, you need Rust 1.91 or newer and Xcode. Xcode 26 ships without the
Metal compiler the build needs, so download it once:

```sh
xcodebuild -downloadComponent MetalToolchain
```

Then build the app and copy it to Applications:

```sh
./build-app.sh
cp -R "target/release/Golem.app" /Applications
```

Open the copy in Applications first, because the first copy you open becomes the login item.
You can turn the login item off in System Settings > General > Login Items.

Click the menu bar icon or press ctrl-option-O to open the board, and press `?` to list the
shortcuts. Press ctrl-option-N anywhere to queue a task or one of your golem aliases. Cmd-plus
and cmd-minus zoom the board, and cmd-0 resets it. The board remembers the zoom level.

Pickup for claude and codex tasks opens a terminal. Terminal.app is the default; set another
in `~/.config/golem/app.toml`:

```toml
terminal = "Ghostty"   # any app that takes -e <command>, such as Alacritty
```
