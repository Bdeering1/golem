//! The new task prompt: a sheet over the board that queues a task from the keyboard.

use std::cell::Cell;

use gpui::{Bounds, PathPromptOptions, TextLayout, canvas, fill, size};

use super::*;
use crate::agent_controls::{BACKENDS, Model, ModelCatalog};
use crate::alias::{self, Alias, AliasTiming};
use crate::ledger::BACKEND_T3;
use crate::new_task::{Field, NewTask, TIMINGS, Timing, folder_text, task_folder_times};

const TEXT_SIZE: f32 = 14.0;
const STEP_MAX_HEIGHT: f32 = 168.0;
const PREVIEW_LINE_LIMIT: usize = 6;
const CHOICE_ROW_HEIGHT: f32 = 26.0;
/// Choice rows start this far left of their column, so their text lines up with the steps.
const CHOICE_PADDING: f32 = 8.0;
const CHOICE_LIST_MAX_HEIGHT: f32 = CHOICE_ROW_HEIGHT * 5.5;
const LABEL_WIDTH: f32 = 64.0;
const SIDE_PADDING: f32 = 12.0;
const ALIAS_NAME_MAX_WIDTH: f32 = 140.0;
const STEP_LABEL: &str = "Then";
const BACKEND_LABEL: &str = "Backend";
const MODEL_LABEL: &str = "Model";
const EFFORT_LABEL: &str = "Effort";
const MORE_MODELS_LABEL: &str = "Other\u{2026}";
const CARET_WIDTH: f32 = 1.5;
const ENTER_SYMBOL: &str = "\u{23ce}";

pub(super) struct NewTaskSheet {
    pub(super) task: NewTask,
    /// The least the panel needs to fit everything the prompt has shown.
    pub(super) panel_height: f64,
    /// Why the last Enter queued nothing.
    error: Option<String>,
    body_scroll: ScrollHandle,
    step_scroll: ScrollHandle,
    /// The alias matches or a picker's list; only one shows at a time.
    choice_scroll: ScrollHandle,
    /// The edited step's text as last drawn, for moving the caret between lines.
    step_layout: Option<TextLayout>,
    /// Whether these have scrolled to the caret and the highlighted choice since the last key.
    is_caret_revealed: Rc<Cell<bool>>,
    is_choice_revealed: Rc<Cell<bool>>,
}

fn timing_label(timing: Timing) -> &'static str {
    match timing {
        Timing::Now => "Now",
        Timing::Reset => "Next reset",
        Timing::At => "At",
    }
}

fn alias_timing_label(timing: &AliasTiming) -> String {
    match timing {
        AliasTiming::Now => timing_label(Timing::Now).to_string(),
        AliasTiming::Reset => timing_label(Timing::Reset).to_string(),
        AliasTiming::At(time) => format!("At {time}"),
        AliasTiming::After(task_id) => format!("After {task_id}"),
    }
}

/// Scrolls just enough to show `target`, unless that was already done.
fn reveal(
    scroll: &ScrollHandle,
    is_revealed: &Cell<bool>,
    target: Bounds<Pixels>,
    window: &mut Window,
) {
    if is_revealed.replace(true) {
        return;
    }
    let viewport = scroll.bounds();
    let hidden_above = (viewport.top() - target.top()).max(px(0.));
    let hidden_below = (target.bottom() - viewport.bottom()).max(px(0.));
    let offset = scroll.offset();
    scroll.set_offset(point(offset.x, offset.y + hidden_above - hidden_below));
    if scroll.offset() != offset {
        window.on_next_frame(|window, _| window.refresh());
    }
}

fn labelled_row(label: &'static str, theme: &Theme) -> Div {
    div()
        .flex()
        .items_start()
        .px(px(SIDE_PADDING))
        .py(px(5.))
        .child(
            div()
                .w(px(LABEL_WIDTH))
                .flex_none()
                .pt(px(2.))
                .text_size(px(12.))
                .text_color(theme.text_3)
                .child(label),
        )
}

fn choice_row(id: impl Into<ElementId>, is_current: bool, theme: &Theme) -> Stateful<Div> {
    div()
        .id(id)
        .relative()
        .flex_none()
        .flex()
        .items_center()
        .gap(px(8.))
        .h(px(CHOICE_ROW_HEIGHT))
        .px(px(CHOICE_PADDING))
        .rounded(px(6.))
        .when(is_current, |this| {
            this.bg(theme.accent_fill).text_color(theme.on_accent)
        })
        .when(!is_current, |this| {
            this.hover(|style| style.bg(theme.hover))
        })
}

/// Holds a value the alias sets, which can't be changed.
fn locked_value(theme: &Theme) -> Div {
    div()
        .h(px(CHOICE_ROW_HEIGHT))
        .flex()
        .items_center()
        .text_color(theme.text_3)
}

fn dim_text(text: String, is_current: bool, theme: &Theme) -> Div {
    div()
        .flex_1()
        .min_w_0()
        .truncate()
        .text_size(px(12.))
        .when(!is_current, |this| this.text_color(theme.text_3))
        .child(text)
}

impl BoardView {
    // ---- opening and closing ----------------------------------------------------------------

    /// Shows the new task prompt over the board, keeping one that's already being written.
    pub(super) fn open_new_task(&mut self, cx: &mut Context<Self>) {
        self.palette = None;
        self.pending = None;
        self.error_detail = None;
        self.is_showing_help = false;
        self.input = Input::None;
        if self.new_task.is_none() {
            self.new_task_count += 1;
            let config = alias::load_config();
            let is_t3_default = config.default_backend == BACKEND_T3;
            let catalog = ModelCatalog::load(&self.snapshot.tasks);
            let mut task = NewTask::new(self.new_task_count, config, catalog);
            task.add_folders(task_folder_times(&self.snapshot.tasks));
            if is_t3_default {
                task.add_folders(self.t3_folder_times.clone());
            }
            let selected = self.selected_row().map(|row| row.task_id.as_str());
            let selected_folder = selected.map(|task_id| self.snapshot.tasks[task_id].cwd.as_str());
            task.open_folder_picker(selected_folder);
            self.new_task = Some(NewTaskSheet {
                task,
                panel_height: MIN_PANEL_HEIGHT,
                error: None,
                body_scroll: ScrollHandle::new(),
                step_scroll: ScrollHandle::new(),
                choice_scroll: ScrollHandle::new(),
                step_layout: None,
                is_caret_revealed: Rc::default(),
                is_choice_revealed: Rc::default(),
            });
            self.fetch_t3_folders(cx);
        }
        cx.notify();
    }

    pub(super) fn refresh_new_task_sources(&mut self, cx: &mut Context<Self>) {
        if let Some(sheet) = self.new_task.as_mut() {
            sheet.task.config = alias::load_config();
            sheet.task.catalog = ModelCatalog::load(&self.snapshot.tasks);
            self.fetch_t3_folders(cx);
        }
    }

    /// Adds T3 Code's projects to the folder list when golem runs tasks there by default.
    fn fetch_t3_folders(&mut self, cx: &mut Context<Self>) {
        let sheet = self.new_task.as_ref();
        let is_t3_default =
            sheet.is_some_and(|sheet| sheet.task.config.default_backend == BACKEND_T3);
        let Some(golem) = self.golem.clone().filter(|_| is_t3_default) else {
            return;
        };
        let job = cx
            .background_executor()
            .spawn(async move { golem.t3_folder_times() });
        cx.spawn(async move |this, cx| {
            let Some(folders) = job.await else {
                return;
            };
            let _ = this.update(cx, |this, cx| {
                if let Some(sheet) = this.new_task.as_mut() {
                    sheet.task.add_folders(folders.clone());
                }
                this.t3_folder_times = folders;
                cx.notify();
            });
        })
        .detach();
    }

    /// Grows the panel to fit the prompt. It doesn't shrink again until the prompt closes, so it
    /// stays still while alias matches come and go.
    fn fit_panel_to_prompt(&mut self, prompt_height: Pixels) {
        let height = f64::from(f32::from(prompt_height) / zoom::factor() + SHEET_TOP * 2.)
            .ceil()
            .min(PANEL_HEIGHT);
        if let Some(sheet) = self.new_task.as_mut() {
            sheet.panel_height = sheet.panel_height.max(height);
        }
    }

    fn close_new_task(&mut self, cx: &mut Context<Self>) {
        self.new_task = None;
        self.place(false, cx);
        cx.notify();
    }

    // ---- actions ----------------------------------------------------------------------------

    fn reopen_folder_picker(&mut self) {
        if let Some(sheet) = self.new_task.as_mut() {
            let folder = sheet.task.folder.clone();
            sheet.task.open_folder_picker(folder.as_deref());
        }
        self.reveal_new_task_focus();
    }

    fn open_model_picker(&mut self) {
        if let Some(sheet) = self.new_task.as_mut() {
            sheet.task.open_model_picker();
        }
        self.reveal_new_task_focus();
    }

    fn pick_model_row(&mut self, index: usize) {
        if let Some(sheet) = self.new_task.as_mut() {
            sheet.error = None;
            sheet.task.pick_model(index);
        }
        self.reveal_new_task_focus();
    }

    /// Picks the folder in this row of the picker, or opens the folder dialog from the last row.
    fn pick_folder_row(&mut self, index: usize, window: &mut Window, cx: &mut Context<Self>) {
        let Some(sheet) = self.new_task.as_mut() else {
            return;
        };
        let folder = (sheet.task.folder_matches().get(index)).map(|folder| folder.to_string());
        let Some(folder) = folder else {
            self.choose_folder(window, cx);
            return;
        };
        sheet.task.pick_folder(folder);
        self.reveal_new_task_focus();
    }

    /// Opens the macOS folder dialog. The board hides meanwhile, since it floats above dialogs.
    fn choose_folder(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        let Some(sheet) = self.new_task.as_mut() else {
            return;
        };
        if sheet.task.is_choosing_folder {
            return;
        }
        sheet.task.is_choosing_folder = true;
        let task_number = sheet.task.id;
        let picked_paths = cx.prompt_for_paths(PathPromptOptions {
            files: false,
            directories: true,
            multiple: false,
            prompt: None,
        });
        self.hide(cx);
        cx.spawn_in(window, async move |this, cx| {
            let paths = picked_paths.await.ok().and_then(Result::ok).flatten();
            let folder = paths.and_then(|paths| paths.into_iter().next());
            let _ = this.update_in(cx, |this, window, cx| {
                let Some(sheet) = this.new_task.as_mut() else {
                    return;
                };
                if sheet.task.id != task_number {
                    return;
                }
                sheet.task.is_choosing_folder = false;
                if let Some(folder) = folder {
                    sheet
                        .task
                        .pick_folder(folder.to_string_lossy().into_owned());
                    this.reveal_new_task_focus();
                }
                if !this.is_visible() {
                    this.show(window, cx);
                }
                cx.notify();
            });
        })
        .detach();
    }

    fn queue_new_task(&mut self, cx: &mut Context<Self>) {
        let Some(sheet) = self.new_task.as_mut() else {
            return;
        };
        if sheet.task.is_queuing {
            return;
        }
        let Some(folder) = sheet.task.folder.clone() else {
            return;
        };
        if sheet.task.alias.is_none() && sheet.task.steps[0].is_blank() {
            sheet.task.field = Field::Step(0);
            return;
        }
        let request = match (&self.golem, sheet.task.run_request(&folder)) {
            (Some(golem), Ok(request)) => Ok((golem.clone(), request)),
            (None, _) => Err(GOLEM_MISSING_TEXT.to_string()),
            (_, Err(error)) => Err(error),
        };
        let (golem, request) = match request {
            Ok(request) => request,
            Err(error) => {
                sheet.error = Some(error);
                return;
            }
        };
        sheet.task.is_queuing = true;
        sheet.error = None;
        let task_number = sheet.task.id;
        let job = cx
            .background_executor()
            .spawn(async move { golem.queue(&request) });
        cx.spawn(async move |this, cx| {
            let result = job.await;
            let _ = this.update(cx, |this, cx| {
                let sheet = this.new_task.as_mut();
                let sheet = sheet.filter(|sheet| sheet.task.id == task_number);
                match result {
                    Ok(task_id) => {
                        if sheet.is_some() {
                            this.close_new_task(cx);
                        }
                        this.reload(cx);
                        this.select_queued_task(&task_id, cx);
                    }
                    Err(message) => match sheet {
                        Some(sheet) => {
                            sheet.task.is_queuing = false;
                            sheet.error = Some(message);
                            cx.notify();
                        }
                        None => this.show_message(message, true, None, None, cx),
                    },
                }
            });
        })
        .detach();
        cx.notify();
    }

    fn select_queued_task(&mut self, task_id: &str, cx: &mut Context<Self>) {
        let rows = &self.snapshot.rows;
        let row = rows
            .iter()
            .find(|row| row.chain_ids.iter().any(|chain_id| chain_id == task_id));
        let Some(row) = row.cloned() else {
            return;
        };
        let deadline = Instant::now() + CHANGE_HIGHLIGHT_DURATION;
        self.just_queued = Some((row.root_id.clone(), deadline));
        self.select_row(&row, cx);
    }

    pub(super) fn add_new_task_step(&mut self, cx: &mut Context<Self>) {
        let Some(sheet) = self.new_task.as_mut() else {
            return;
        };
        if sheet.task.is_queuing || sheet.task.picker().is_some() {
            return;
        }
        sheet.task.add_step();
        self.reveal_new_task_focus();
        cx.notify();
    }

    fn pick_alias(&mut self, alias: Alias) {
        if let Some(sheet) = self.new_task.as_mut() {
            sheet.task.pick_alias(alias);
        }
        self.reveal_new_task_focus();
    }

    fn focus_new_task_field(&mut self, field: Field) {
        if let Some(sheet) = self.new_task.as_mut() {
            sheet.task.field = field;
        }
        self.reveal_new_task_focus();
    }

    /// Scrolls to the focused field, its caret and the highlighted choice on the next draw. The
    /// sheet's blocks are the prompt, the alias's preview, the added steps, the folder, the
    /// backend, the model, the effort and the timing.
    pub(super) fn reveal_new_task_focus(&mut self) {
        let Some(sheet) = self.new_task.as_ref() else {
            return;
        };
        let step_count = sheet.task.steps.len();
        let block_index = match sheet.task.field {
            Field::Step(0) => 0,
            Field::Step(index) => index + 1,
            Field::Folder => step_count + 1,
            Field::Backend => step_count + 2,
            Field::Model => step_count + 3,
            Field::Effort => step_count + 4,
            Field::Timing => step_count + 5,
        };
        sheet.body_scroll.scroll_to_item(block_index);
        sheet.is_caret_revealed.set(false);
        sheet.is_choice_revealed.set(false);
    }

    // ---- keyboard ---------------------------------------------------------------------------

    /// After an edit: highlights the first match.
    pub(super) fn after_new_task_edit(&mut self) {
        if let Some(sheet) = self.new_task.as_mut() {
            sheet.task.match_index = 0;
            if let Some(picker) = sheet.task.picker_mut() {
                picker.index = 0;
            }
        }
    }

    /// Moves the alias or picker highlight, the focused control's choice, or the caret by a line.
    pub(super) fn move_in_new_task(&mut self, delta: isize) {
        let Some(sheet) = self.new_task.as_mut() else {
            return;
        };
        if sheet.task.is_queuing {
            return;
        }
        if sheet.task.picker().is_some() {
            sheet.task.move_picker_highlight(delta);
            return;
        }
        let match_count = sheet.task.matches().len();
        match sheet.task.field {
            Field::Step(_) if match_count > 0 => {
                sheet.task.match_index = wrapped_index(sheet.task.match_index, delta, match_count);
            }
            Field::Step(_) => sheet.move_caret_by_line(delta),
            Field::Folder => {}
            Field::Backend => {
                sheet.error = None;
                sheet.task.move_backend(delta);
            }
            Field::Model => {
                sheet.error = None;
                sheet.task.move_model(delta);
            }
            Field::Effort => {
                sheet.error = None;
                sheet.task.move_effort(delta);
            }
            Field::Timing => {
                sheet.error = None;
                sheet.task.move_timing(delta);
            }
        }
    }

    pub(super) fn handle_new_task_key(
        &mut self,
        event: &KeyDownEvent,
        typed: &str,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        let key = event.keystroke.key.as_str();
        let Some(sheet) = self.new_task.as_mut() else {
            return;
        };
        if let Some(picker) = sheet.task.picker() {
            let index = picker.index;
            let is_model_picker = sheet.task.model_picker.is_some();
            match key {
                KEY_ESCAPE if is_model_picker => {
                    sheet.task.model_picker = None;
                    self.reveal_new_task_focus();
                }
                KEY_ESCAPE if sheet.task.folder.is_none() => self.close_new_task(cx),
                KEY_ESCAPE => {
                    sheet.task.close_folder_picker();
                    self.reveal_new_task_focus();
                }
                KEY_ENTER if is_model_picker => self.pick_model_row(index),
                KEY_ENTER => self.pick_folder_row(index, window, cx),
                KEY_DOWN => self.move_in_new_task(1),
                KEY_UP => self.move_in_new_task(-1),
                _ => {
                    self.edit_active_input(key, typed);
                }
            }
            return;
        }
        if key == KEY_ESCAPE {
            self.close_new_task(cx);
            return;
        }
        if sheet.task.is_queuing {
            return;
        }
        let matches = sheet.task.matches();
        let highlighted = matches.get(sheet.task.match_index).copied().cloned();
        match (key, sheet.task.field) {
            (KEY_ENTER, Field::Step(_)) if event.keystroke.modifiers.shift => {
                self.edit_active_input(KEY_INSERT, "\n");
            }
            (KEY_ENTER, Field::Folder) => self.reopen_folder_picker(),
            (KEY_ENTER, Field::Model) => self.open_model_picker(),
            (KEY_ENTER, _) => self.queue_new_task(cx),
            (KEY_DOWN, _) => self.move_in_new_task(1),
            (KEY_UP, _) => self.move_in_new_task(-1),
            ("tab", _) => match highlighted {
                Some(alias) if !event.keystroke.modifiers.shift => self.pick_alias(alias),
                _ => {
                    let delta = if event.keystroke.modifiers.shift {
                        -1
                    } else {
                        1
                    };
                    sheet.task.move_field(delta);
                    self.reveal_new_task_focus();
                }
            },
            // A held backspace that empties the step stops there.
            (KEY_BACKSPACE, Field::Step(_)) if !event.is_held && sheet.task.remove_empty_step() => {
                self.reveal_new_task_focus();
            }
            ("left" | "right", Field::Backend | Field::Model | Field::Effort) => {
                self.move_in_new_task(if key == "left" { -1 } else { 1 });
            }
            ("left" | "right", Field::Timing)
                if sheet.task.timing != Timing::At || sheet.task.time.text.is_empty() =>
            {
                sheet.task.move_timing(if key == "left" { -1 } else { 1 });
            }
            (_, field) => {
                if field == Field::Timing && is_printable(typed) {
                    sheet.task.timing = Timing::At;
                }
                self.edit_active_input(key, typed);
            }
        }
    }

    /// Pastes into the focused field, keeping a step's line breaks.
    pub(super) fn paste_into_new_task(&mut self, text: &str) {
        let Some(sheet) = self.new_task.as_mut() else {
            return;
        };
        if sheet.task.is_queuing {
            return;
        }
        let single_line_text = text.split_whitespace().collect::<Vec<_>>().join(" ");
        let text = match (sheet.task.picker(), sheet.task.field) {
            (Some(_), _) => single_line_text,
            (None, Field::Step(_)) => text.replace("\r\n", "\n"),
            (None, Field::Timing) => {
                sheet.task.timing = Timing::At;
                single_line_text
            }
            (None, _) => return,
        };
        self.edit_active_input(KEY_INSERT, &text);
    }

    // ---- rendering --------------------------------------------------------------------------

    fn render_step_input(
        &mut self,
        index: usize,
        theme: &Theme,
        cx: &mut Context<Self>,
    ) -> AnyElement {
        let Some(sheet) = self.new_task.as_mut() else {
            return div().into_any_element();
        };
        let input = &sheet.task.steps[index];
        let is_focused = sheet.task.field == Field::Step(index);
        let is_empty = input.text.is_empty();
        let shown_text = match (is_empty, index) {
            (false, _) => input.text.clone(),
            (true, 0) if sheet.task.alias.is_some() => "Arguments".to_string(),
            (true, 0) => "Prompt or alias".to_string(),
            (true, _) => "Next prompt".to_string(),
        };
        let caret_index = input.text.len() - input.caret.min(input.text.len());
        let selection = selection_range(&input.text, input.caret, input.anchor);
        let is_caret_shown = is_focused && selection.is_none();
        let selection_style = HighlightStyle {
            background_color: Some(theme.accent_soft),
            ..Default::default()
        };
        let text = StyledText::new(shown_text).with_highlights(
            selection
                .filter(|_| is_focused)
                .map(|range| (range, selection_style)),
        );
        let layout = text.layout().clone();
        if is_focused {
            sheet.step_layout = Some(layout.clone());
        }
        let caret_color = theme.accent;
        let (caret_layout, scroll) = (layout.clone(), sheet.step_scroll.clone());
        let is_revealed = sheet.is_caret_revealed.clone();
        let caret = canvas(
            move |_, window, _| {
                let position = caret_layout.position_for_index(caret_index)?;
                let caret_size = size(px(CARET_WIDTH), caret_layout.line_height());
                let caret_bounds = Bounds::new(position, caret_size);
                reveal(&scroll, &is_revealed, caret_bounds, window);
                Some(caret_bounds)
            },
            move |_, caret_bounds, window, _| {
                if let Some(caret_bounds) = caret_bounds.filter(|_| is_caret_shown) {
                    window.paint_quad(fill(caret_bounds, caret_color));
                }
            },
        );
        let drag_layout = layout.clone();
        div()
            .id(("new-task-step", index))
            .flex_1()
            .min_w_0()
            .max_h(px(STEP_MAX_HEIGHT))
            .overflow_y_scroll()
            .when(is_focused, |this| this.track_scroll(&sheet.step_scroll))
            .text_size(px(TEXT_SIZE))
            .when(is_empty, |this| this.text_color(theme.text_3))
            .on_mouse_down(
                MouseButton::Left,
                cx.listener(move |this, event: &MouseDownEvent, _, cx| {
                    this.focus_new_task_field(Field::Step(index));
                    this.place_step_caret(&layout, event.position, event.modifiers.shift);
                    cx.notify();
                }),
            )
            .on_mouse_move(cx.listener(move |this, event: &MouseMoveEvent, _, cx| {
                let is_dragging = event.pressed_button == Some(MouseButton::Left);
                let field = this.new_task.as_ref().map(|sheet| sheet.task.field);
                if is_dragging && field == Some(Field::Step(index)) {
                    this.place_step_caret(&drag_layout, event.position, true);
                    cx.notify();
                }
            }))
            .child(div().relative().child(text).when(is_focused, |this| {
                this.child(caret.absolute().top_0().left_0().size_full())
            }))
            .into_any_element()
    }

    /// Moves the edited step's caret to the clicked character; extending keeps the selection's
    /// other end.
    fn place_step_caret(
        &mut self,
        layout: &TextLayout,
        position: gpui::Point<Pixels>,
        is_extending: bool,
    ) {
        let Some(sheet) = self.new_task.as_mut() else {
            return;
        };
        let Some(input) = sheet.task.input_mut() else {
            return;
        };
        let (Ok(index) | Err(index)) = layout.index_for_position(position);
        let caret = input.text.len() - index.min(input.text.len());
        input.anchor = if is_extending {
            input.anchor.or(Some(input.caret))
        } else {
            Some(caret)
        };
        input.caret = caret;
    }

    fn render_alias_matches(&self, theme: &Theme, cx: &mut Context<Self>) -> Option<AnyElement> {
        let sheet = self.new_task.as_ref()?;
        let matches = sheet.task.matches();
        if matches.is_empty() {
            return None;
        }
        let rows = matches.iter().enumerate().map(|(index, alias)| {
            let is_current = index == sheet.task.match_index;
            let picked = (*alias).clone();
            let prompt = alias.expand(&[], None).prompt;
            choice_row(("alias-match", index), is_current, theme)
                .on_click(cx.listener(move |this, _: &ClickEvent, _, cx| {
                    this.pick_alias(picked.clone());
                    cx.notify();
                }))
                .child(
                    div()
                        .flex_none()
                        .max_w(px(ALIAS_NAME_MAX_WIDTH))
                        .truncate()
                        .font_weight(FontWeight::MEDIUM)
                        .child(alias.name.clone()),
                )
                .child(dim_text(
                    board::first_line(&prompt).to_string(),
                    is_current,
                    theme,
                ))
                .when(is_current, |this| {
                    this.child(sheet.choice_revealer())
                        .child(filled_kbd("\u{21e5}", theme))
                })
        });
        Some(
            div()
                .id("alias-matches")
                .max_h(px(CHOICE_LIST_MAX_HEIGHT))
                .overflow_y_scroll()
                .track_scroll(&sheet.choice_scroll)
                .mx(px(4.))
                .pb(px(5.))
                .children(rows)
                .into_any_element(),
        )
    }

    /// The agent prompt and steps an alias queues, before the steps added to it.
    fn render_alias_preview(&self, theme: &Theme) -> Option<Div> {
        let expansion = self.new_task.as_ref()?.task.expansion()?;
        let text = |text: String| {
            div()
                .flex_1()
                .min_w_0()
                .line_clamp(PREVIEW_LINE_LIMIT)
                .text_color(theme.text_2)
                .child(text)
        };
        let prompt = (!expansion.prompt.is_empty())
            .then(|| labelled_row("Runs", theme).child(text(expansion.prompt)));
        let steps = (expansion.then.into_iter())
            .map(|step| labelled_row(STEP_LABEL, theme).child(text(step)));
        Some(div().children(prompt).children(steps))
    }

    fn folder_labels(folder: &str, is_current: bool, theme: &Theme) -> [Div; 2] {
        let (name, parent) = folder_text(folder);
        [
            div()
                .min_w_0()
                .truncate()
                .text_ellipsis_middle()
                .child(name),
            dim_text(parent, is_current, theme).text_ellipsis_start(),
        ]
    }

    fn folder_row(folder: &str, index: usize, is_current: bool, theme: &Theme) -> Stateful<Div> {
        choice_row(("folder", index), is_current, theme)
            .children(Self::folder_labels(folder, is_current, theme))
    }

    fn render_folder(&self, theme: &Theme, cx: &mut Context<Self>) -> Option<Div> {
        let task = &self.new_task.as_ref()?.task;
        let folder = task.effective_folder()?;
        let labelled = labelled_row("Folder", theme).items_center();
        if task.is_folder_locked() {
            return Some(
                labelled.child(
                    locked_value(theme)
                        .flex_1()
                        .min_w_0()
                        .gap(px(8.))
                        .children(Self::folder_labels(&folder, false, theme)),
                ),
            );
        }
        let is_focused = task.field == Field::Folder;
        let row = Self::folder_row(&folder, 0, is_focused, theme)
            .flex_1()
            .min_w_0()
            .ml(px(-CHOICE_PADDING))
            .when(is_focused, |this| {
                this.child(filled_kbd(ENTER_SYMBOL, theme))
            })
            .on_click(cx.listener(|this, _: &ClickEvent, _, cx| {
                this.reopen_folder_picker();
                cx.notify();
            }));
        Some(labelled.child(row))
    }

    fn render_folder_picker(&self, theme: &Theme, cx: &mut Context<Self>) -> Option<Div> {
        let sheet = self.new_task.as_ref()?;
        let current = sheet.task.folder_picker.as_ref()?.index;
        let folders = sheet.task.folder_matches();
        let dialog_row = choice_row("other-folder", current == folders.len(), theme)
            .child("Other folder\u{2026}");
        let rows = (folders.iter().enumerate())
            .map(|(index, folder)| Self::folder_row(folder, index, index == current, theme))
            .chain([dialog_row])
            .enumerate()
            .map(|(index, row)| {
                row.when(index == current, |this| this.child(sheet.choice_revealer()))
                    .on_click(cx.listener(move |this, _: &ClickEvent, window, cx| {
                        this.pick_folder_row(index, window, cx);
                        cx.notify();
                    }))
            });
        let list = sheet.picker_list("folders").children(rows);
        let search = self.render_search_row("folder-query", "Search folders", theme, cx);
        Some(div().flex().flex_col().min_h_0().child(search).child(list))
    }

    fn render_model_picker(&self, theme: &Theme, cx: &mut Context<Self>) -> Option<Div> {
        let sheet = self.new_task.as_ref()?;
        let current = sheet.task.model_picker.as_ref()?.index;
        let matches = sheet.task.model_matches();
        let is_t3 = sheet.task.agent_controls().backend == BACKEND_T3;
        let rows = matches.iter().enumerate().map(|(index, model)| {
            let is_current = index == current;
            let detail = if is_t3 {
                format!("{} \u{b7} {}", model.provider, model.slug)
            } else {
                model.slug.clone()
            };
            choice_row(("model", index), is_current, theme)
                .child(div().flex_none().child(model.name.clone()))
                .child(dim_text(detail, is_current, theme))
                .when(is_current, |this| this.child(sheet.choice_revealer()))
                .on_click(cx.listener(move |this, _: &ClickEvent, _, cx| {
                    this.pick_model_row(index);
                    cx.notify();
                }))
        });
        let no_matches = matches.is_empty().then(|| {
            locked_value(theme)
                .px(px(CHOICE_PADDING))
                .child("No matches")
        });
        let list = (sheet.picker_list("models"))
            .children(rows)
            .children(no_matches);
        let search = self.render_search_row("model-query", "Search all models", theme, cx);
        Some(div().flex().flex_col().min_h_0().child(search).child(list))
    }

    /// A row of choices for the field, picked by index.
    fn render_choices(
        &self,
        field: Field,
        label: &'static str,
        choices: Vec<(String, bool)>,
        pick: fn(&mut NewTask, usize),
        theme: &Theme,
        cx: &mut Context<Self>,
    ) -> Div {
        let is_focused = (self.new_task.as_ref()).is_some_and(|sheet| sheet.task.field == field);
        let choices = (choices.into_iter().enumerate()).map(|(index, (choice, is_picked))| {
            choice_row((label, index), is_picked && is_focused, theme)
                .when(is_picked && !is_focused, |this| this.bg(theme.fill))
                .on_click(cx.listener(move |this, _: &ClickEvent, _, cx| {
                    if let Some(sheet) = this.new_task.as_mut() {
                        sheet.error = None;
                        pick(&mut sheet.task, index);
                    }
                    this.focus_new_task_field(field);
                    cx.notify();
                }))
                .child(choice)
        });
        labelled_row(label, theme).child(
            div()
                .ml(px(-CHOICE_PADDING))
                .flex_1()
                .min_w_0()
                .flex()
                .flex_wrap()
                .gap(px(2.))
                .children(choices),
        )
    }

    /// The backend, model and effort rows. The last two are empty when there's nothing to pick.
    fn render_agent(&self, theme: &Theme, cx: &mut Context<Self>) -> Option<[Div; 3]> {
        let task = &self.new_task.as_ref()?.task;
        let controls = task.agent_controls();
        let locked_row = |label, value| {
            labelled_row(label, theme)
                .items_center()
                .child(locked_value(theme).child(value))
        };

        let backend = if controls.is_backend_locked {
            locked_row(BACKEND_LABEL, controls.backend.clone())
        } else {
            let choices = BACKENDS.map(|name| (name.to_string(), name == controls.backend));
            let pick = NewTask::pick_backend;
            self.render_choices(
                Field::Backend,
                BACKEND_LABEL,
                choices.into(),
                pick,
                theme,
                cx,
            )
            .items_center()
        };

        let model = if let Some(name) = controls.locked_model {
            // The claude CLI can read a short name such as `opus` as another version.
            let model = controls.model.filter(|model| model.slug == name);
            let label = model.map_or(name, |model| model.name.clone());
            locked_row(MODEL_LABEL, label)
        } else if controls.models.is_empty() {
            div()
        } else {
            let current = controls.model.map(Model::id);
            let suggested = (controls.suggested_models.iter())
                .map(|model| (controls.model_label(model), current == Some(model.id())));
            let more_label = if task.field == Field::Model {
                format!("{MORE_MODELS_LABEL} {ENTER_SYMBOL}")
            } else {
                MORE_MODELS_LABEL.to_string()
            };
            let choices = suggested.chain([(more_label, false)]).collect();
            let pick = NewTask::pick_suggested_model;
            self.render_choices(Field::Model, MODEL_LABEL, choices, pick, theme, cx)
        };

        let effort = if let Some(id) = controls.locked_effort {
            let label = controls.effort.map_or(id, |level| level.label.clone());
            locked_row(EFFORT_LABEL, label)
        } else if controls.effort_levels.is_empty() {
            div()
        } else {
            let current = controls.effort.map(|level| &level.id);
            let choices = (controls.effort_levels.iter())
                .map(|level| (level.label.clone(), current == Some(&level.id)))
                .collect();
            let pick = NewTask::pick_effort;
            self.render_choices(Field::Effort, EFFORT_LABEL, choices, pick, theme, cx)
        };
        Some([backend, model, effort])
    }

    fn render_timing(&self, theme: &Theme, cx: &mut Context<Self>) -> Option<Div> {
        let sheet = self.new_task.as_ref()?;
        let row = labelled_row("Start", theme).items_center();
        if let Some(timing) = sheet.task.locked_timing() {
            let label = alias_timing_label(&timing);
            return Some(row.child(locked_value(theme).child(label)));
        }
        let is_focused = sheet.task.field == Field::Timing;
        let choices = TIMINGS.into_iter().enumerate().map(|(index, timing)| {
            let is_picked = sheet.task.timing == timing;
            let is_time_shown = timing == Timing::At && is_picked;
            let is_editing = is_time_shown && is_focused;
            let typed_time = &sheet.task.time.text;
            let time = div()
                .min_w_0()
                .flex()
                .when(is_editing, |this| {
                    this.child(self.editing_text("new-task-time", 13., theme, cx))
                })
                .when(!is_editing, |this| this.child(typed_time.clone()))
                .when(typed_time.is_empty(), |this| {
                    this.child(div().text_color(theme.text_3).child("9pm"))
                });
            choice_row(
                ("timing", index),
                is_picked && is_focused && !is_editing,
                theme,
            )
            .when(is_picked && !is_focused, |this| this.bg(theme.fill))
            // Lighter than the other choices' highlight, so the caret shows on it.
            .when(is_editing, |this| this.bg(theme.accent_soft))
            .on_click(cx.listener(move |this, _: &ClickEvent, _, cx| {
                if let Some(sheet) = this.new_task.as_mut() {
                    sheet.error = None;
                    sheet.task.timing = timing;
                }
                this.focus_new_task_field(Field::Timing);
                cx.notify();
            }))
            .child(timing_label(timing))
            .when(is_time_shown, |this| this.min_w_0().child(time))
        });
        Some(
            row.child(
                div()
                    .ml(px(-CHOICE_PADDING))
                    .min_w_0()
                    .flex()
                    .gap(px(2.))
                    .children(choices),
            ),
        )
    }

    pub(super) fn render_new_task(
        &mut self,
        theme: &Theme,
        cx: &mut Context<Self>,
    ) -> Option<AnyElement> {
        let is_picking = self.new_task.as_ref()?.task.picker().is_some();
        // The prompt is drawn at its full height, and the panel then grows to fit it.
        let available_height = if is_picking {
            self.panel_height()
        } else {
            PANEL_HEIGHT
        };
        let max_height = available_height - f64::from(SHEET_TOP) * 2.;
        let picker =
            (self.render_folder_picker(theme, cx)).or_else(|| self.render_model_picker(theme, cx));
        let content = match picker {
            Some(picker) => picker,
            None => self.render_task_prompt(theme, cx)?,
        };
        Some(
            self.scrim(theme)
                .when(!is_picking, |this| {
                    this.on_children_prepainted(cx.processor(
                        |this, bounds: Vec<Bounds<Pixels>>, _, _| {
                            this.fit_panel_to_prompt(bounds[0].size.height);
                        },
                    ))
                })
                .id("new-task")
                .occlude()
                .pt(px(SHEET_TOP))
                .on_click(cx.listener(|this, _: &ClickEvent, _, cx| {
                    let is_blank = |sheet: &NewTaskSheet| sheet.task.is_blank();
                    if this.new_task.as_ref().is_some_and(is_blank) {
                        this.close_new_task(cx);
                    }
                }))
                .child(
                    content
                        .id("new-task-box")
                        .w(px(self.sheet_width(SMALL_SHEET_MAX_WIDTH)))
                        .max_h(px(max_height as f32))
                        .rounded(px(12.))
                        .overflow_hidden()
                        .bg(theme.panel)
                        .border_1()
                        .border_color(theme.line)
                        .on_click(|_, _, cx| cx.stop_propagation()),
                )
                .into_any_element(),
        )
    }

    fn render_task_prompt(&mut self, theme: &Theme, cx: &mut Context<Self>) -> Option<Div> {
        let step_count = self.new_task.as_ref()?.task.steps.len();
        let prompt = self.render_step_input(0, theme, cx);
        let steps: Vec<Div> = (1..step_count)
            .map(|index| {
                labelled_row(STEP_LABEL, theme).child(self.render_step_input(index, theme, cx))
            })
            .collect();
        let matches = self.render_alias_matches(theme, cx);
        let preview = self.render_alias_preview(theme);
        let folder = self.render_folder(theme, cx)?;
        let agent = self.render_agent(theme, cx)?;
        let timing = self.render_timing(theme, cx)?;
        let sheet = self.new_task.as_ref()?;
        let queue_label = if sheet.task.is_queuing {
            "Queuing"
        } else {
            "Queue"
        };
        // On the folder and model, Return opens a picker instead.
        let queue_key = if matches!(sheet.task.field, Field::Folder | Field::Model) {
            ""
        } else {
            ENTER_SYMBOL
        };
        let alias = sheet.task.alias.as_ref().map(|alias| {
            div()
                .flex_none()
                .max_w(px(ALIAS_NAME_MAX_WIDTH))
                .truncate()
                .px(px(6.))
                .rounded(px(5.))
                .bg(theme.accent_soft)
                .text_size(px(TEXT_SIZE))
                .font_weight(FontWeight::MEDIUM)
                .child(alias.name.clone())
        });
        let body = div()
            .id("new-task-body")
            .flex_1()
            .min_h_0()
            .overflow_y_scroll()
            .track_scroll(&sheet.body_scroll)
            .child(
                div()
                    .flex()
                    .items_start()
                    .gap(px(8.))
                    .px(px(SIDE_PADDING))
                    .py(px(11.))
                    .children(alias)
                    .child(prompt)
                    .child(kbd("esc", theme)),
            )
            .child(div().children(matches).children(preview))
            .children(steps)
            .child(folder.border_t_1().border_color(theme.line))
            .children(agent)
            .child(timing);
        let error = sheet.error.clone().map(|error| {
            let error_icon = icon(theme::status_icon(Status::Failed), 12., theme.red);
            div()
                .flex()
                .flex_none()
                .gap(px(8.))
                .px(px(SIDE_PADDING))
                .pt(px(6.))
                .text_size(px(12.))
                .child(div().flex_none().pt(px(3.)).child(error_icon))
                .child(div().flex_1().min_w_0().child(error))
        });
        let buttons = div()
            .flex()
            .flex_none()
            .gap(px(8.))
            .p(px(SIDE_PADDING))
            .child(
                Self::sheet_button(
                    "add-step",
                    "Add step".to_string(),
                    "\u{2318}\u{23ce}",
                    false,
                    false,
                    theme,
                )
                .on_click(cx.listener(|this, _: &ClickEvent, _, cx| this.add_new_task_step(cx))),
            )
            .child(
                Self::sheet_button(
                    "queue",
                    queue_label.to_string(),
                    queue_key,
                    true,
                    false,
                    theme,
                )
                .when(sheet.task.is_queuing, |this| this.opacity(0.55))
                .on_click(cx.listener(|this, _: &ClickEvent, _, cx| {
                    this.queue_new_task(cx);
                    cx.notify();
                })),
            );
        Some(
            div()
                .flex()
                .flex_col()
                .child(body)
                .children(error)
                .child(buttons),
        )
    }
}

impl NewTaskSheet {
    fn picker_list(&self, id: &'static str) -> Stateful<Div> {
        div()
            .id(id)
            .flex_1()
            .min_h_0()
            .overflow_y_scroll()
            .track_scroll(&self.choice_scroll)
            .p(px(5.))
    }

    /// A child for the highlighted choice that scrolls the list to it. `scroll_to_item` can't:
    /// it measures against the list that last used the handle.
    fn choice_revealer(&self) -> impl IntoElement + use<> {
        let (scroll, is_revealed) = (self.choice_scroll.clone(), self.is_choice_revealed.clone());
        canvas(
            move |bounds, window, _| reveal(&scroll, &is_revealed, bounds, window),
            |_, _, _, _| {},
        )
        .absolute()
        .inset_0()
    }

    fn move_caret_by_line(&mut self, delta: isize) {
        let (Some(layout), Some(input)) = (&self.step_layout, self.task.input_mut()) else {
            return;
        };
        let caret_index = input.text.len() - input.caret.min(input.text.len());
        let Some(position) = layout.position_for_index(caret_index) else {
            return;
        };
        let line_height = layout.line_height();
        let y = position.y + line_height * (delta as f32 + 0.5);
        let (Ok(index) | Err(index)) = layout.index_for_position(point(position.x, y));
        input.caret = input.text.len() - index.min(input.text.len());
        input.anchor = None;
    }
}
