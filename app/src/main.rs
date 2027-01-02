mod agent_controls;
mod alias;
mod app;
mod board;
mod golem_cli;
mod ledger;
mod login_item;
mod macos;
mod new_task;
mod theme;
mod zoom;

use app::PanelRequest;
use global_hotkey::hotkey::{Code, HotKey, Modifiers};
use global_hotkey::{GlobalHotKeyEvent, GlobalHotKeyManager, HotKeyState};
use gpui::{
    ActivationPolicy, App, AppContext, Bounds, WindowBackgroundAppearance, WindowBounds,
    WindowKind, WindowOptions, point, px, size,
};
use tray_icon::{MouseButton, MouseButtonState, TrayIconEvent};

fn main() {
    gpui_platform::application()
        .with_assets(theme::Assets)
        .run(|cx: &mut App| {
            cx.set_activation_policy(ActivationPolicy::Accessory);
            login_item::enable_once();
            let (request_sender, request_receiver) = futures::channel::mpsc::unbounded();
            let tray_sender = request_sender.clone();
            TrayIconEvent::set_event_handler(Some(move |event: TrayIconEvent| {
                if let TrayIconEvent::Click {
                    button: MouseButton::Left,
                    button_state: MouseButtonState::Down,
                    ..
                } = event
                {
                    let _ = tray_sender.unbounded_send(PanelRequest::Toggle);
                }
            }));
            let hotkey = |code| HotKey::new(Some(Modifiers::CONTROL | Modifiers::ALT), code);
            let (toggle_hotkey, new_task_hotkey) = (hotkey(Code::KeyO), hotkey(Code::KeyN));
            GlobalHotKeyEvent::set_event_handler(Some(move |event: GlobalHotKeyEvent| {
                if event.state == HotKeyState::Pressed {
                    let request = if event.id == new_task_hotkey.id() {
                        PanelRequest::NewTask
                    } else {
                        PanelRequest::Toggle
                    };
                    let _ = request_sender.unbounded_send(request);
                }
            }));
            // Another app may hold one of the hotkeys; the other still works.
            let hotkey_manager = GlobalHotKeyManager::new().ok();
            for hotkey in [toggle_hotkey, new_task_hotkey] {
                if let Some(manager) = &hotkey_manager {
                    let _ = manager.register(hotkey);
                }
            }
            let options = WindowOptions {
                window_bounds: Some(WindowBounds::Windowed(Bounds::new(
                    point(px(0.), px(0.)),
                    size(px(440.), px(640.)),
                ))),
                titlebar: None,
                focus: false,
                show: false,
                kind: WindowKind::PopUp,
                is_movable: false,
                is_resizable: false,
                is_minimizable: false,
                // Low Power Mode's frame limit delays the draw after a resize, which shows the old
                // contents stretched to the new size.
                low_power_frame_interval: None,
                window_background: WindowBackgroundAppearance::Transparent,
                ..Default::default()
            };
            cx.open_window(options, |window, cx| {
                cx.new(|cx| app::BoardView::new(window, cx, request_receiver, hotkey_manager))
            })
            .expect("board window can be created");
        });
}
