use super::*;
use crate::worker::{FsEntry, MonitorPayload, TermExecResult};
use crossterm::event::{KeyCode, KeyEvent, KeyModifiers, MouseButton, MouseEvent, MouseEventKind};
use tokio::sync::mpsc;

    fn ke(code: KeyCode, modifiers: KeyModifiers) -> KeyEvent {
        KeyEvent::new(code, modifiers)
    }

    #[tokio::test]
    async fn test_arrow_navigation_and_cursor_restore_local_and_remote() {
        let root = std::env::temp_dir().join(format!("kgsh_nav_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&root);
        let sub_a = root.join("alpha_dir");
        let sub_b = root.join("beta_dir");
        std::fs::create_dir_all(&sub_a).unwrap();
        std::fs::create_dir_all(&sub_b).unwrap();
        std::fs::write(sub_b.join("train.py"), "print('hi')\n").unwrap();
        std::fs::write(root.join(".hidden"), "secret").unwrap();
        std::fs::write(root.join("notes.txt"), "hello").unwrap();

        let (tx, _rx) = mpsc::unbounded_channel();
        let bridge = PythonBridge::discover(None);
        let mut app = App::new(root.clone(), "1".into(), bridge, tx);
        app.left_pane = PaneKind::LocalFiles(LocalPaneState::new(root.clone()));
        app.right_pane = PaneKind::RemoteFiles(RemotePaneState::new("/kaggle/working"));
        app.active_side = Side::Left;
        app.input_focus = InputFocus::None;

        // Hidden dotfile filtered out by default
        if let PaneKind::LocalFiles(ref lp) = app.left_pane {
            assert!(!lp.entries.iter().any(|e| e.name == ".hidden"));
            assert_eq!(lp.entries[0].name, "..");
        }

        // Toggle dotfiles via `.`
        app.handle_key(ke(KeyCode::Char('.'), KeyModifiers::NONE));
        if let PaneKind::LocalFiles(ref lp) = app.left_pane {
            assert!(lp.entries.iter().any(|e| e.name == ".hidden"));
        }
        app.handle_key(ke(KeyCode::Char('.'), KeyModifiers::NONE));

        // Move cursor to `beta_dir` and enter via Right arrow
        let beta_idx = match &app.left_pane {
            PaneKind::LocalFiles(lp) => lp.entries.iter().position(|e| e.name == "beta_dir").unwrap(),
            _ => panic!("expected local"),
        };
        if let PaneKind::LocalFiles(ref mut lp) = app.left_pane {
            lp.cursor = beta_idx;
        }
        app.handle_key(ke(KeyCode::Right, KeyModifiers::NONE));
        if let PaneKind::LocalFiles(ref lp) = app.left_pane {
            assert_eq!(lp.dir, sub_b);
            assert!(lp.entries.iter().any(|e| e.name == "train.py"));
        }

        // Right arrow on file `train.py` opens Preview Drawer; Right arrow again promotes to FileEditor
        let train_idx = match &app.left_pane {
            PaneKind::LocalFiles(lp) => lp.entries.iter().position(|e| e.name == "train.py").unwrap(),
            _ => panic!("expected local"),
        };
        if let PaneKind::LocalFiles(ref mut lp) = app.left_pane {
            lp.cursor = train_idx;
        }
        app.handle_key(ke(KeyCode::Right, KeyModifiers::NONE));
        assert!(app.preview_drawer.is_some());
        app.handle_key(ke(KeyCode::Right, KeyModifiers::NONE));
        assert!(matches!(app.modal, Some(Modal::FileEditor(_))));
        app.modal = None;
        app.preview_drawer = None;

        // Left arrow returns to parent and restores cursor onto `beta_dir`
        app.handle_key(ke(KeyCode::Left, KeyModifiers::NONE));
        if let PaneKind::LocalFiles(ref lp) = app.left_pane {
            assert_eq!(lp.dir, root);
            assert_eq!(lp.entries[lp.cursor].name, "beta_dir");
        }

        // Space toggles selection (skipping `..`) and advances cursor
        if let PaneKind::LocalFiles(ref mut lp) = app.left_pane {
            lp.cursor = 0; // `..`
        }
        app.handle_key(ke(KeyCode::Char(' '), KeyModifiers::NONE));
        if let PaneKind::LocalFiles(ref lp) = app.left_pane {
            assert!(lp.selected.is_empty());
            assert_eq!(lp.cursor, 1);
        }
        app.handle_key(ke(KeyCode::Char(' '), KeyModifiers::NONE));
        if let PaneKind::LocalFiles(ref lp) = app.left_pane {
            assert_eq!(lp.selected.len(), 1);
            assert_eq!(lp.cursor, 2);
        }

        // Shift+A selects all non-`..`, Shift+A again clears all
        app.handle_key(ke(KeyCode::Char('A'), KeyModifiers::SHIFT));
        if let PaneKind::LocalFiles(ref lp) = app.left_pane {
            assert_eq!(lp.selected.len(), 3); // alpha_dir, beta_dir, notes.txt
        }
        app.handle_key(ke(KeyCode::Char('A'), KeyModifiers::SHIFT));
        if let PaneKind::LocalFiles(ref lp) = app.left_pane {
            assert!(lp.selected.is_empty());
        }

        // Copy notes.txt into sub_a via c + navigate_into + p
        let notes_idx = match &app.left_pane {
            PaneKind::LocalFiles(lp) => lp.entries.iter().position(|e| e.name == "notes.txt").unwrap(),
            _ => panic!("expected local"),
        };
        if let PaneKind::LocalFiles(ref mut lp) = app.left_pane {
            lp.cursor = notes_idx;
        }
        app.handle_key(ke(KeyCode::Char('c'), KeyModifiers::NONE));
        assert!(app.file_clipboard.is_some());
        if let PaneKind::LocalFiles(ref mut lp) = app.left_pane {
            lp.navigate_into(sub_a.clone());
        }
        app.handle_key(ke(KeyCode::Char('p'), KeyModifiers::NONE));
        assert!(sub_a.join("notes.txt").exists());

        // Live filter `/`
        app.handle_key(ke(KeyCode::Left, KeyModifiers::NONE));
        app.handle_key(ke(KeyCode::Char('/'), KeyModifiers::NONE));
        app.handle_key(ke(KeyCode::Char('n'), KeyModifiers::NONE));
        app.handle_key(ke(KeyCode::Char('o'), KeyModifiers::NONE));
        app.handle_key(ke(KeyCode::Char('t'), KeyModifiers::NONE));
        if let PaneKind::LocalFiles(ref lp) = app.left_pane {
            assert_eq!(lp.entries.iter().filter(|e| e.name != "..").count(), 1);
        }
        app.handle_key(ke(KeyCode::Enter, KeyModifiers::NONE));
        assert_eq!(app.input_focus, InputFocus::None);

        // Shift+Right switches focus Left -> Right; Shift+Left switches Right -> Left
        app.handle_key(ke(KeyCode::Right, KeyModifiers::SHIFT));
        assert_eq!(app.active_side, Side::Right);

        // Remote FsListDone + navigate_remote_up cursor restoration
        app.handle_msg(AppMsg::FsListDone {
            side: Side::Right,
            dir: "/kaggle/working/exp1".into(),
            entries: vec![FsEntry {
                name: "ckpt.pt".into(),
                path: "/kaggle/working/exp1/ckpt.pt".into(),
                is_dir: false,
                size_bytes: 1024,
                mtime: 100.0,
            }],
        });
        if let PaneKind::RemoteFiles(ref rp) = app.right_pane {
            assert_eq!(rp.entries[0].name, "..");
            assert_eq!(rp.entries[0].path, "/kaggle/working");
        }
        app.navigate_remote_up(Side::Right);
        if let PaneKind::RemoteFiles(ref rp) = app.right_pane {
            assert_eq!(rp.pending_select_name.as_deref(), Some("exp1"));
        }
        app.handle_msg(AppMsg::FsListDone {
            side: Side::Right,
            dir: "/kaggle/working".into(),
            entries: vec![
                FsEntry { name: "aaa".into(), path: "/kaggle/working/aaa".into(), is_dir: true, size_bytes: 0, mtime: 10.0 },
                FsEntry { name: "exp1".into(), path: "/kaggle/working/exp1".into(), is_dir: true, size_bytes: 0, mtime: 10.0 },
            ],
        });
        if let PaneKind::RemoteFiles(ref rp) = app.right_pane {
            assert_eq!(rp.entries[rp.cursor].name, "exp1");
        }

        app.handle_key(ke(KeyCode::Left, KeyModifiers::SHIFT));
        assert_eq!(app.active_side, Side::Left);

        let _ = std::fs::remove_dir_all(&root);
    }

    #[tokio::test]
    async fn test_drag_selection_extracts_pane_clamped_text() {
        use ratatui::backend::TestBackend;
        use ratatui::Terminal;

        let dir = std::env::temp_dir().join(format!("kgsh_sel_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        let _ = std::fs::create_dir_all(&dir);
        let (tx, _rx) = mpsc::unbounded_channel();
        let bridge = PythonBridge::discover(None);
        let mut app = App::new(dir.clone(), "1".into(), bridge, tx);
        app.push_activity(ActivityEvent {
            ts: 1.0,
            slot: "1".into(),
            caller: "tui".into(),
            kind: "term_exec".into(),
            summary: "$ python loop.py".into(),
            detail: "epoch 1/10 loss=0.42\nepoch 2/10 loss=0.31".into(),
            exit_code: Some(0),
            duration_sec: Some(1.2),
            seq: None,
        });

        let mut terminal = Terminal::new(TestBackend::new(120, 32)).unwrap();
        terminal
            .draw(|f| {
                crate::ui::render(f, &mut app);
                app.capture_screen_snapshot(f.buffer_mut());
            })
            .unwrap();

        let lr = app.rects.left_rect;
        let ax = lr.x + 2;
        let ay = lr.y + 1;
        let bx = lr.right().saturating_sub(2);
        let by = (lr.y + 4).min(lr.bottom().saturating_sub(3));
        app.handle_mouse(MouseEvent {
            kind: MouseEventKind::Down(MouseButton::Left),
            column: ax,
            row: ay,
            modifiers: KeyModifiers::NONE,
        });
        app.handle_mouse(MouseEvent {
            kind: MouseEventKind::Drag(MouseButton::Left),
            column: bx,
            row: by,
            modifiers: KeyModifiers::NONE,
        });
        app.handle_mouse(MouseEvent {
            kind: MouseEventKind::Up(MouseButton::Left),
            column: bx,
            row: by,
            modifiers: KeyModifiers::NONE,
        });

        let sel = app.selection.expect("drag selection should be recorded");
        assert!(!sel.dragging);
        let txt = app.extract_selected_text(sel);
        assert!(txt.contains("python loop.py") || txt.contains("epoch"));
        // Clamped strictly inside panel border: no vertical box border at col lr.x
        assert!(!txt.lines().any(|l| l.starts_with('┌') || l.starts_with('└')));

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn test_running_exec_and_pty_live_progress_updates() {
        use crate::worker::PtyLive;

        let dir = std::env::temp_dir().join(format!("kgsh_live_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        let _ = std::fs::create_dir_all(&dir);
        let (tx, _rx) = mpsc::unbounded_channel();
        let bridge = PythonBridge::discover(None);
        let mut app = App::new(dir.clone(), "1".into(), bridge, tx);

        assert!(!app.has_live_work());
        app.handle_msg(AppMsg::MonitorOk {
            slot: "1".into(),
            rtt_ms: 25.0,
            payload: MonitorPayload {
                status: WorkerStatus::default(),
                jobs: vec![],
                latest_seq: 1,
                events: vec![],
                log_chunk: None,
                pty_live: Some(PtyLive {
                    running: true,
                    session: "default".into(),
                    command: "python3 -u train.py".into(),
                    elapsed_sec: 3.5,
                    output: "step 1/100\nstep 2/100\nstep 3/100".into(),
                }),
                ..Default::default()
            },
        });

        assert!(app.has_live_work());
        let run = app.running_exec.as_ref().expect("running_exec should be active");
        assert_eq!(run.command, "python3 -u train.py");
        assert!(run.live_output.contains("step 3/100"));
        assert!(run.worker_has_live);

        app.handle_msg(AppMsg::ExecDone {
            slot: "1".into(),
            cmd: "python3 -u train.py".into(),
            res: TermExecResult {
                output: "done".into(),
                exit_code: 0,
                duration_sec: 5.0,
                cwd: "/kaggle/working".into(),
            },
        });
        assert!(app.running_exec.is_none());

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn test_file_editor_drag_and_shift_selection_copies_clean_code_only() {
        use ratatui::backend::TestBackend;
        use ratatui::Terminal;

        let dir = std::env::temp_dir().join(format!("kgsh_ed_sel_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        let _ = std::fs::create_dir_all(&dir);
        let (tx, _rx) = mpsc::unbounded_channel();
        let bridge = PythonBridge::discover(None);
        let mut app = App::new(dir.clone(), "1".into(), bridge, tx);
        app.modal = Some(Modal::FileEditor(EditorModalState {
            is_local: false,
            is_new: false,
            path: TextField::new("/kaggle/working/script.py"),
            lines: vec![
                "for i in range(0, 10000):".into(),
                "    print(\"hello\")".into(),
            ],
            cur_row: 0,
            cur_col: 0,
            sel_anchor: None,
            scroll_row: 0,
            readonly: false,
            focus_path: false,
            ..Default::default()
        }));

        let mut terminal = Terminal::new(TestBackend::new(120, 32)).unwrap();
        terminal
            .draw(|f| {
                crate::ui::render(f, &mut app);
                app.capture_screen_snapshot(f.buffer_mut());
            })
            .unwrap();

        let body = app.rects.editor_body_rect;
        let code = app.rects.editor_code_rect;
        // Start drag inside line-number gutter at row 0; drag through row 1 end
        app.handle_mouse(MouseEvent {
            kind: MouseEventKind::Down(MouseButton::Left),
            column: body.x + 1,
            row: body.y,
            modifiers: KeyModifiers::NONE,
        });
        app.handle_mouse(MouseEvent {
            kind: MouseEventKind::Drag(MouseButton::Left),
            column: code.x + 40,
            row: body.y + 1,
            modifiers: KeyModifiers::NONE,
        });
        app.handle_mouse(MouseEvent {
            kind: MouseEventKind::Up(MouseButton::Left),
            column: code.x + 40,
            row: body.y + 1,
            modifiers: KeyModifiers::NONE,
        });

        let selected = match &app.modal {
            Some(Modal::FileEditor(m)) => m.selected_text().expect("editor selection active"),
            _ => panic!("expected editor modal"),
        };
        assert_eq!(selected, "for i in range(0, 10000):\n    print(\"hello\")");
        assert!(!selected.contains("Path"));
        assert!(!selected.contains("1 │"));
        assert!(!selected.contains("2 │"));
        assert!(!selected.contains("/kaggle/working/script.py"));
        assert!(app.selection.is_none());

        // Boundary Shift+Down on last line extends to end of line; Shift+Up on line 0 extends to start
        app.handle_key(ke(KeyCode::Home, KeyModifiers::CONTROL));
        app.handle_key(ke(KeyCode::Down, KeyModifiers::CONTROL | KeyModifiers::SHIFT));
        app.handle_key(ke(KeyCode::Down, KeyModifiers::SHIFT));
        if let Some(Modal::FileEditor(ref m)) = app.modal {
            assert_eq!(m.selected_text().as_deref(), Some("for i in range(0, 10000):\n    print(\"hello\")"));
        }
        app.handle_key(ke(KeyCode::Home, KeyModifiers::CONTROL));
        app.handle_key(ke(KeyCode::Right, KeyModifiers::CONTROL | KeyModifiers::SHIFT));
        if let Some(Modal::FileEditor(ref m)) = app.modal {
            assert_eq!(m.selected_text().as_deref(), Some("for "));
        }
        app.handle_key(ke(KeyCode::Up, KeyModifiers::SHIFT));
        if let Some(Modal::FileEditor(ref m)) = app.modal {
            assert_eq!(m.cur_col, 0);
            assert_eq!(m.selected_text(), None);
        }
        app.handle_key(ke(KeyCode::Right, KeyModifiers::CONTROL | KeyModifiers::SHIFT));
        if let Some(Modal::FileEditor(ref m)) = app.modal {
            assert_eq!(m.selected_text().as_deref(), Some("for "));
        }
        app.handle_key(ke(KeyCode::Char('x'), KeyModifiers::NONE));
        if let Some(Modal::FileEditor(ref m)) = app.modal {
            assert_eq!(m.lines[0], "xi in range(0, 10000):");
        }
        app.handle_key(ke(KeyCode::Char('a'), KeyModifiers::CONTROL));
        if let Some(Modal::FileEditor(ref m)) = app.modal {
            assert_eq!(m.selected_text().as_deref(), Some("xi in range(0, 10000):\n    print(\"hello\")"));
        }
        app.handle_key(ke(KeyCode::Delete, KeyModifiers::NONE));
        if let Some(Modal::FileEditor(ref m)) = app.modal {
            assert_eq!(m.lines, vec![String::new()]);
        }

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_text_field_shift_and_ctrl_shift_selection() {
        let mut tf = TextField::new("python train_model.py");
        tf.home_ext(false);
        assert_eq!(tf.selection_range(), None);

        tf.move_right_ext(true);
        tf.move_right_ext(true);
        assert_eq!(tf.selected_text().as_deref(), Some("py"));

        tf.move_word_right_ext(true);
        assert_eq!(tf.selected_text().as_deref(), Some("python "));

        tf.backspace();
        assert_eq!(tf.value, "train_model.py");
        assert_eq!(tf.cursor, 0);

        tf.end_ext(true);
        assert_eq!(tf.selected_text().as_deref(), Some("train_model.py"));
        tf.insert_str("eval.py");
        assert_eq!(tf.value, "eval.py");
        assert_eq!(tf.selection_range(), None);

        tf.select_all();
        assert_eq!(tf.selected_text().as_deref(), Some("eval.py"));
    }

    #[tokio::test]
    async fn test_shell_and_preview_drag_strip_gutters_and_headers() {
        use ratatui::backend::TestBackend;
        use ratatui::Terminal;

        let dir = std::env::temp_dir().join(format!("kgsh_clean_copy_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        let _ = std::fs::create_dir_all(&dir);
        let (tx, _rx) = mpsc::unbounded_channel();
        let bridge = PythonBridge::discover(None);
        let mut app = App::new(dir.clone(), "1".into(), bridge, tx);
        app.input_focus = InputFocus::None;
        app.push_activity(ActivityEvent {
            ts: 1.0,
            slot: "1".into(),
            caller: "tui".into(),
            kind: "term_exec".into(),
            summary: "$ echo clean".into(),
            detail: "line_alpha\nline_beta".into(),
            exit_code: Some(0),
            duration_sec: Some(0.1),
            seq: None,
        });
        app.preview_drawer = Some(PreviewDrawerState {
            target_path: "/kaggle/working/demo.py".into(),
            title: "/kaggle/working/demo.py".into(),
            subtitle: "PY · 24 B".into(),
            lines: vec!["x = 1".into(), "print(x)".into()],
            scroll: 0,
        });

        let mut terminal = Terminal::new(TestBackend::new(120, 36)).unwrap();
        terminal
            .draw(|f| {
                crate::ui::render(f, &mut app);
                app.capture_screen_snapshot(f.buffer_mut());
            })
            .unwrap();

        // Shell drag across gutter cols strips `│ ` and `│   `
        let sr = app.rects.shell_content_rect;
        app.handle_mouse(MouseEvent {
            kind: MouseEventKind::Down(MouseButton::Left),
            column: sr.x,
            row: sr.y,
            modifiers: KeyModifiers::NONE,
        });
        app.handle_mouse(MouseEvent {
            kind: MouseEventKind::Drag(MouseButton::Left),
            column: sr.right().saturating_sub(1),
            row: (sr.y + 2).min(sr.bottom().saturating_sub(1)),
            modifiers: KeyModifiers::NONE,
        });
        app.handle_mouse(MouseEvent {
            kind: MouseEventKind::Up(MouseButton::Left),
            column: sr.right().saturating_sub(1),
            row: (sr.y + 2).min(sr.bottom().saturating_sub(1)),
            modifiers: KeyModifiers::NONE,
        });
        let shell_txt = app.extract_selected_text(app.selection.unwrap());
        assert!(shell_txt.contains("echo clean"));
        assert!(shell_txt.contains("line_alpha"));
        assert!(!shell_txt.lines().any(|l| l.contains('│')));
        assert!(!shell_txt.contains("[NAV]"));

        // Keyboard Shift+Up multiple lines + Ctrl+Shift+Up + Shift+Down in BOTH INPUT & NAV modes
        app.selection = None;
        app.input_focus = InputFocus::ShellPrompt;
        app.handle_key(ke(KeyCode::Up, KeyModifiers::SHIFT));
        let kb_sel1 = app.selection.expect("Shift+Up selects bottom line in ShellPrompt mode");
        assert!(app.extract_selected_text(kb_sel1).contains("line_beta"));

        app.handle_key(ke(KeyCode::Up, KeyModifiers::CONTROL | KeyModifiers::SHIFT));
        let kb_sel2 = app.selection.expect("Ctrl+Shift+Up extends upward cleanly");
        let two_lines = app.extract_selected_text(kb_sel2);
        assert!(two_lines.contains("line_alpha"));
        assert!(two_lines.contains("line_beta"));
        assert!(!two_lines.lines().any(|l| l.contains('│')));

        app.handle_key(ke(KeyCode::Down, KeyModifiers::SHIFT));
        let shrunk = app.extract_selected_text(app.selection.unwrap());
        assert!(!shrunk.contains("line_alpha"));
        assert!(shrunk.contains("line_beta"));

        app.input_focus = InputFocus::None;
        app.selection = None;
        app.handle_key(ke(KeyCode::Up, KeyModifiers::SHIFT));
        assert_eq!(app.active_side, Side::Left);
        let kb_sel = app.selection.expect("Shift+Up creates Shell selection in NAV mode");
        assert!(app.extract_selected_text(kb_sel).contains("line_beta"));

        // Preview drawer drag starting inside gutter strips `   1 │ `
        let pb = app.rects.preview_body_rect;
        let pc = app.rects.preview_code_rect;
        app.handle_mouse(MouseEvent {
            kind: MouseEventKind::Down(MouseButton::Left),
            column: pb.x + 1,
            row: pb.y,
            modifiers: KeyModifiers::NONE,
        });
        app.handle_mouse(MouseEvent {
            kind: MouseEventKind::Drag(MouseButton::Left),
            column: pc.x + 20,
            row: pb.y + 1,
            modifiers: KeyModifiers::NONE,
        });
        app.handle_mouse(MouseEvent {
            kind: MouseEventKind::Up(MouseButton::Left),
            column: pc.x + 20,
            row: pb.y + 1,
            modifiers: KeyModifiers::NONE,
        });
        let pv_txt = app.extract_selected_text(app.selection.unwrap());
        assert_eq!(pv_txt, "x = 1\nprint(x)");

        // Preview drawer keyboard Shift+Down selects clean code without gutter
        app.selection = None;
        app.active_side = Side::Right; // non-Shell/Logs/Hub pane falls back to PreviewDrawer when open
        app.handle_key(ke(KeyCode::Down, KeyModifiers::SHIFT));
        app.handle_key(ke(KeyCode::Down, KeyModifiers::CONTROL | KeyModifiers::SHIFT));
        let pv_kb = app.extract_selected_text(app.selection.unwrap());
        assert_eq!(pv_kb, "x = 1\nprint(x)");

        // Plain click on line 1 of PreviewDrawer + Shift+Up selects line 0..1 cleanly
        app.handle_mouse(MouseEvent {
            kind: MouseEventKind::Down(MouseButton::Left),
            column: pc.x + 2,
            row: pb.y + 1,
            modifiers: KeyModifiers::NONE,
        });
        app.handle_mouse(MouseEvent {
            kind: MouseEventKind::Up(MouseButton::Left),
            column: pc.x + 2,
            row: pb.y + 1,
            modifiers: KeyModifiers::NONE,
        });
        app.handle_key(ke(KeyCode::Up, KeyModifiers::SHIFT));
        app.handle_key(ke(KeyCode::Up, KeyModifiers::SHIFT));
        assert_eq!(app.extract_selected_text(app.selection.unwrap()), "x = 1\nprint(x)");

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn test_workers_modal_tab_switches_both_ways() {
        let dir = std::env::temp_dir().join(format!("kgsh_workers_tab_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        let _ = std::fs::create_dir_all(&dir);
        let (tx, _rx) = mpsc::unbounded_channel();
        let bridge = PythonBridge::discover(None);
        let mut app = App::new(dir.clone(), "1".into(), bridge, tx);

        app.open_workers_modal(0);
        assert!(matches!(app.modal, Some(Modal::Workers(ref m)) if m.tab == 0));

        // Tab cycles smoothly 0 -> 1 -> 2 -> 0 across all 3 tabs
        app.handle_key(ke(KeyCode::Tab, KeyModifiers::NONE));
        assert!(matches!(app.modal, Some(Modal::Workers(ref m)) if m.tab == 1));

        // Move to middle field (`Target Slot(s)`, idx 4), Tab must advance 1 -> 2 (Quick Attach)
        for _ in 0..4 {
            app.handle_key(ke(KeyCode::Down, KeyModifiers::NONE));
        }
        assert!(matches!(app.modal, Some(Modal::Workers(ref m)) if m.field_idx == 4));
        app.handle_key(ke(KeyCode::Tab, KeyModifiers::NONE));
        assert!(matches!(app.modal, Some(Modal::Workers(ref m)) if m.tab == 2));
        // Tab from 2 wraps cleanly back to 0
        app.handle_key(ke(KeyCode::Tab, KeyModifiers::NONE));
        assert!(matches!(app.modal, Some(Modal::Workers(ref m)) if m.tab == 0));

        // Right on Tab 0 -> Tab 1; BackTab cycles 1 -> 0 -> 2 -> 1
        app.handle_key(ke(KeyCode::Right, KeyModifiers::NONE));
        assert!(matches!(app.modal, Some(Modal::Workers(ref m)) if m.tab == 1));
        app.handle_key(ke(KeyCode::BackTab, KeyModifiers::SHIFT));
        assert!(matches!(app.modal, Some(Modal::Workers(ref m)) if m.tab == 0));
        app.handle_key(ke(KeyCode::BackTab, KeyModifiers::SHIFT));
        assert!(matches!(app.modal, Some(Modal::Workers(ref m)) if m.tab == 2));
        app.handle_key(ke(KeyCode::BackTab, KeyModifiers::SHIFT));
        assert!(matches!(app.modal, Some(Modal::Workers(ref m)) if m.tab == 1));

        // Alt+Right / Alt+Left cycle smoothly across all 3 tabs
        app.handle_key(ke(KeyCode::Left, KeyModifiers::ALT));
        assert!(matches!(app.modal, Some(Modal::Workers(ref m)) if m.tab == 0));
        app.handle_key(ke(KeyCode::Right, KeyModifiers::ALT));
        assert!(matches!(app.modal, Some(Modal::Workers(ref m)) if m.tab == 1));
        app.handle_key(ke(KeyCode::Right, KeyModifiers::ALT));
        assert!(matches!(app.modal, Some(Modal::Workers(ref m)) if m.tab == 2));
        app.handle_key(ke(KeyCode::Right, KeyModifiers::ALT));
        assert!(matches!(app.modal, Some(Modal::Workers(ref m)) if m.tab == 0));
        app.handle_key(ke(KeyCode::Left, KeyModifiers::ALT));
        assert!(matches!(app.modal, Some(Modal::Workers(ref m)) if m.tab == 2));

        // Alt+1 / Alt+2 / Alt+3 jump directly to modal tabs WITHOUT mutating ShellViewMode!
        app.shell_view_mode = ShellViewMode::Human;
        app.handle_key(ke(KeyCode::Char('3'), KeyModifiers::ALT));
        assert!(matches!(app.modal, Some(Modal::Workers(ref m)) if m.tab == 2));
        assert_eq!(app.shell_view_mode, ShellViewMode::Human);
        app.handle_key(ke(KeyCode::Char('1'), KeyModifiers::ALT));
        assert!(matches!(app.modal, Some(Modal::Workers(ref m)) if m.tab == 0));
        assert_eq!(app.shell_view_mode, ShellViewMode::Human);
        app.handle_key(ke(KeyCode::Char('2'), KeyModifiers::ALT));
        assert!(matches!(app.modal, Some(Modal::Workers(ref m)) if m.tab == 1));
        assert_eq!(app.shell_view_mode, ShellViewMode::Human);

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn test_v101_editor_truncation_readonly_dirty_guard_and_save_flow() {
        let dir = std::env::temp_dir().join(format!("kgsh_ed_v101_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        let _ = std::fs::create_dir_all(&dir);
        let (tx, _rx) = mpsc::unbounded_channel();
        let bridge = PythonBridge::discover(None);
        let mut app = App::new(dir.clone(), "1".into(), bridge, tx);

        // 1. Truncated remote file MUST open strictly READ-ONLY to prevent 64KB+ tail truncation!
        app.handle_msg(AppMsg::FsReadDone {
            path: "/kaggle/working/large_train.py".into(),
            content: "import torch\n".into(),
            truncated: true,
            is_binary: false,
            size_bytes: 500_000,
        });
        match &app.modal {
            Some(Modal::FileEditor(m)) => {
                assert!(m.readonly);
                assert!(m.readonly_reason.contains("truncated"));
            }
            _ => panic!("expected FileEditor modal"),
        }
        // Typing in readonly editor must not mutate lines or set dirty
        app.handle_key(ke(KeyCode::Char('Z'), KeyModifiers::NONE));
        if let Some(Modal::FileEditor(ref m)) = app.modal {
            assert_eq!(m.lines[0], "import torch");
            assert!(!m.dirty);
        }
        // Esc closes clean readonly editor immediately
        app.handle_key(ke(KeyCode::Esc, KeyModifiers::NONE));
        assert!(app.modal.is_none());

        // 2. Editable local file: dirty Esc requires confirmation; Ctrl+S keeps editor open until FsSaveDone!
        let local_py = dir.join("model.py");
        std::fs::write(&local_py, "x = 1\n").unwrap();
        app.open_local_file_editor(local_py);
        assert!(matches!(app.modal, Some(Modal::FileEditor(ref m)) if !m.readonly && !m.dirty));

        app.handle_key(ke(KeyCode::Char('#'), KeyModifiers::NONE));
        assert!(matches!(app.modal, Some(Modal::FileEditor(ref m)) if m.dirty && !m.confirm_discard));

        // First Esc warns instead of discarding unsaved edits
        app.handle_key(ke(KeyCode::Esc, KeyModifiers::NONE));
        assert!(matches!(app.modal, Some(Modal::FileEditor(ref m)) if m.confirm_discard));
        // Second Esc confirms discard
        app.handle_key(ke(KeyCode::Esc, KeyModifiers::NONE));
        assert!(app.modal.is_none());

        // Re-open remote non-truncated file, edit, then FsSaveDone(ok=true) closes modal cleanly
        app.handle_msg(AppMsg::FsReadDone {
            path: "/kaggle/working/small.py".into(),
            content: "lr = 1e-4\n".into(),
            truncated: false,
            is_binary: false,
            size_bytes: 10,
        });
        app.handle_key(ke(KeyCode::End, KeyModifiers::NONE));
        app.handle_key(ke(KeyCode::Enter, KeyModifiers::NONE));
        app.handle_key(ke(KeyCode::Tab, KeyModifiers::NONE));
        if let Some(Modal::FileEditor(ref m)) = app.modal {
            assert_eq!(m.lines[1], "    ");
            assert!(m.dirty);
        }
        // Failed save keeps modal open with dirty=true!
        app.handle_msg(AppMsg::FsSaveDone {
            path: "/kaggle/working/small.py".into(),
            ok: false,
            err: "HTTP 524".into(),
        });
        assert!(matches!(app.modal, Some(Modal::FileEditor(ref m)) if m.dirty && !m.saving));
        // Successful save clears dirty/saving while keeping editor open; single Esc then closes cleanly
        app.handle_msg(AppMsg::FsSaveDone {
            path: "/kaggle/working/small.py".into(),
            ok: true,
            err: String::new(),
        });
        assert!(matches!(app.modal, Some(Modal::FileEditor(ref m)) if !m.dirty && !m.saving));
        app.handle_key(ke(KeyCode::Esc, KeyModifiers::NONE));
        assert!(app.modal.is_none());

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn test_v101_yank_buffer_osc52_and_bracketed_paste_sanitization() {
        let dir = std::env::temp_dir().join(format!("kgsh_clip_v101_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        let _ = std::fs::create_dir_all(&dir);
        let (tx, _rx) = mpsc::unbounded_channel();
        let bridge = PythonBridge::discover(None);
        let mut app = App::new(dir.clone(), "1".into(), bridge, tx);

        // OSC 52 sequence validation
        assert_eq!(
            build_osc52_sequence("hello"),
            Some("\x1b]52;c;aGVsbG8=\x07".to_string())
        );
        assert_eq!(build_osc52_sequence(""), None);
        assert_eq!(build_osc52_sequence(&"A".repeat(60_000)), None);

        // Ctrl+X + Ctrl+V in ShellPrompt preserves cut text via internal yank_buffer on headless SSH!
        app.input_focus = InputFocus::ShellPrompt;
        app.prompt = TextField::new("torchrun train.py");
        app.prompt.select_all();
        app.handle_key(ke(KeyCode::Char('x'), KeyModifiers::CONTROL));
        assert_eq!(app.prompt.value, "");
        assert_eq!(app.yank_buffer, "torchrun train.py");

        app.handle_key(ke(KeyCode::Char('v'), KeyModifiers::CONTROL));
        assert_eq!(app.prompt.value, "torchrun train.py");

        // Bracketed paste strips ESC / C0 terminal injection bytes
        app.prompt = TextField::new("");
        app.handle_paste("echo safe\x1b[2J\x07\r\necho line2".into());
        assert!(!app.prompt.value.contains('\x1b'));
        assert!(!app.prompt.value.contains('\x07'));
        assert!(app.prompt.value.contains("echo safe"));

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn test_v101_poll_in_flight_and_tui_session_isolation() {
        use crate::worker::PtyLive;
        use std::collections::BTreeMap;

        let dir = std::env::temp_dir().join(format!("kgsh_iso_v101_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        let _ = std::fs::create_dir_all(&dir);
        let (tx, _rx) = mpsc::unbounded_channel();
        let bridge = PythonBridge::discover(None);
        let mut app = App::new(dir.clone(), "1".into(), bridge, tx);

        // Agent PTY running in `pty_sessions_live["default"]` must NOT hijack TUI's `running_exec`!
        let mut live_map = BTreeMap::new();
        live_map.insert(
            "default".to_string(),
            PtyLive {
                running: true,
                session: "default".into(),
                command: "agent_secret_scan.py".into(),
                elapsed_sec: 2.0,
                output: "agent out".into(),
            },
        );
        app.handle_msg(AppMsg::MonitorOk {
            slot: "1".into(),
            rtt_ms: 12.0,
            payload: MonitorPayload {
                pty_sessions_live: live_map,
                ..Default::default()
            },
        });
        assert!(app.running_exec.is_none());

        // Batch poll respects `poll_backoff_until` before spawning Python subprocess
        app.sessions.insert(
            "batch-1".into(),
            ActiveSession {
                slot: "batch-1".into(),
                mode: "batch".into(),
                kernel_ref: "alice/kgsh-batch-1-abc123".into(),
                ..Default::default()
            },
        );
        app.current_slot = "batch-1".into();
        app.poll_backoff_until = Some(Instant::now() + Duration::from_secs(30));
        app.poll_tick();
        assert!(app.poll_in_flight.is_empty());

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn test_v11_file_editor_undo_redo_bounded_and_dirty_restore() {
        let dir = std::env::temp_dir().join(format!("kgsh_ed_undo_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        let (tx, _rx) = mpsc::unbounded_channel();
        let bridge = PythonBridge::discover(None);
        let mut app = App::new(dir.clone(), "1".into(), bridge, tx);

        let local_f = dir.join("undo_demo.py");
        std::fs::write(&local_f, "x = 1\n").unwrap();
        app.open_local_file_editor(local_f);

        // Type 'a', 'b', Enter, Tab
        app.handle_key(ke(KeyCode::End, KeyModifiers::NONE));
        app.handle_key(ke(KeyCode::Char('a'), KeyModifiers::NONE));
        app.handle_key(ke(KeyCode::Char('b'), KeyModifiers::NONE));
        app.handle_key(ke(KeyCode::Enter, KeyModifiers::NONE));
        app.handle_key(ke(KeyCode::Tab, KeyModifiers::NONE));
        if let Some(Modal::FileEditor(ref m)) = app.modal {
            assert_eq!(m.lines, vec!["x = 1ab", "    "]);
            assert!(m.dirty);
            assert_eq!(m.undo_stack.len(), 4);
        }

        // Ctrl+Z undoes Tab -> Enter -> 'b' -> 'a' and restores dirty=false!
        app.handle_key(ke(KeyCode::Char('z'), KeyModifiers::CONTROL));
        if let Some(Modal::FileEditor(ref m)) = app.modal {
            assert_eq!(m.lines, vec!["x = 1ab", ""]);
            assert_eq!(m.redo_stack.len(), 1);
        }
        app.handle_key(ke(KeyCode::Char('z'), KeyModifiers::CONTROL));
        app.handle_key(ke(KeyCode::Char('z'), KeyModifiers::CONTROL));
        app.handle_key(ke(KeyCode::Char('z'), KeyModifiers::CONTROL));
        if let Some(Modal::FileEditor(ref m)) = app.modal {
            assert_eq!(m.lines, vec!["x = 1"]);
            assert!(!m.dirty);
            assert_eq!(m.redo_stack.len(), 4);
        }

        // Ctrl+Y redoes 'a', Ctrl+Shift+Z redoes 'b'
        app.handle_key(ke(KeyCode::Char('y'), KeyModifiers::CONTROL));
        if let Some(Modal::FileEditor(ref m)) = app.modal {
            assert_eq!(m.lines, vec!["x = 1a"]);
            assert!(m.dirty);
        }
        app.handle_key(ke(KeyCode::Char('Z'), KeyModifiers::CONTROL | KeyModifiers::SHIFT));
        if let Some(Modal::FileEditor(ref m)) = app.modal {
            assert_eq!(m.lines, vec!["x = 1ab"]);
        }

        // Save (Ctrl+S) marks prior history dirty so undoing past save sets dirty=true
        app.handle_key(ke(KeyCode::Char('s'), KeyModifiers::CONTROL));
        if let Some(Modal::FileEditor(ref m)) = app.modal {
            assert!(!m.dirty);
        }
        app.handle_key(ke(KeyCode::Char('z'), KeyModifiers::CONTROL));
        if let Some(Modal::FileEditor(ref m)) = app.modal {
            assert!(m.dirty);
            assert_eq!(m.lines, vec!["x = 1a"]);
        }

        // Bounded history: 120 edits must cap undo_stack at MAX_UNDO_HISTORY (100)
        for _ in 0..120 {
            app.handle_key(ke(KeyCode::Char('q'), KeyModifiers::NONE));
        }
        if let Some(Modal::FileEditor(ref m)) = app.modal {
            assert_eq!(m.undo_stack.len(), MAX_UNDO_HISTORY);
            assert!(m.redo_stack.is_empty());
        }

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn test_v11_file_editor_incremental_find_unicode_safe_and_esc_keeps_editor() {
        use ratatui::backend::TestBackend;
        use ratatui::Terminal;

        let dir = std::env::temp_dir().join(format!("kgsh_ed_find_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        let (tx, _rx) = mpsc::unbounded_channel();
        let bridge = PythonBridge::discover(None);
        let mut app = App::new(dir.clone(), "1".into(), bridge, tx);

        // Includes Turkish İ (expands UTF-8 length on lowercase!), Vietnamese, CJK, and repeated targets
        app.modal = Some(Modal::FileEditor(EditorModalState {
            is_local: false,
            is_new: false,
            path: TextField::new("/kaggle/working/unicode.py"),
            lines: vec![
                "İstanbul Tiếng Việt 日本語 alpha".into(),
                "beta tiếng việt gamma".into(),
                "ALPHA end Tiếng Việt".into(),
            ],
            dirty: true,
            ..Default::default()
        }));

        // Ctrl+F opens find bar without closing editor
        app.handle_key(ke(KeyCode::Char('f'), KeyModifiers::CONTROL));
        assert!(matches!(app.modal, Some(Modal::FileEditor(ref m)) if m.find_open));

        // Type "alpha" incrementally -> finds both "alpha" (row 0) and "ALPHA" (row 2) without panicking on İ
        for ch in "alpha".chars() {
            app.handle_key(ke(KeyCode::Char(ch), KeyModifiers::NONE));
        }
        if let Some(Modal::FileEditor(ref m)) = app.modal {
            assert_eq!(m.find_matches.len(), 2);
            assert_eq!(m.find_idx, 0);
            assert_eq!(m.cur_row, 0);
        }

        // Render with find bar open & highlighted matches
        let mut terminal = Terminal::new(TestBackend::new(120, 32)).unwrap();
        terminal.draw(|f| crate::ui::render(f, &mut app)).unwrap();
        let screen: String = terminal
            .backend()
            .buffer()
            .content
            .iter()
            .map(|c| c.symbol())
            .collect();
        assert!(screen.contains("Find:"));
        assert!(screen.contains("[1/2]"));

        // Enter / F3 advances to next match (row 2), wraps around, Shift+F3 steps back
        app.handle_key(ke(KeyCode::Enter, KeyModifiers::NONE));
        if let Some(Modal::FileEditor(ref m)) = app.modal {
            assert_eq!(m.find_idx, 1);
            assert_eq!(m.cur_row, 2);
        }
        app.handle_key(ke(KeyCode::F(3), KeyModifiers::NONE));
        if let Some(Modal::FileEditor(ref m)) = app.modal {
            assert_eq!(m.find_idx, 0);
            assert_eq!(m.cur_row, 0);
        }
        app.handle_key(ke(KeyCode::F(3), KeyModifiers::SHIFT));
        if let Some(Modal::FileEditor(ref m)) = app.modal {
            assert_eq!(m.find_idx, 1);
            assert_eq!(m.cur_row, 2);
        }

        // Esc closes ONLY the find bar — editor stays open and confirm_discard stays false!
        app.handle_key(ke(KeyCode::Esc, KeyModifiers::NONE));
        match &app.modal {
            Some(Modal::FileEditor(m)) => {
                assert!(!m.find_open);
                assert!(!m.confirm_discard);
                assert!(m.dirty);
            }
            _ => panic!("Esc while find_open must NOT close FileEditor"),
        }

        // F3 still works after closing find bar
        app.handle_key(ke(KeyCode::F(3), KeyModifiers::NONE));
        if let Some(Modal::FileEditor(ref m)) = app.modal {
            assert_eq!(m.find_idx, 0);
            assert_eq!(m.cur_row, 0);
        }

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn test_v11_file_editor_unicode_width_cursor_vietnamese_and_cjk() {
        use ratatui::backend::TestBackend;
        use ratatui::Terminal;

        // NFD decomposed Vietnamese: "tie\u{0302}\u{0301}ng" = 7 chars, 5 visual cols
        let nfd_vi = "tie\u{0302}\u{0301}ng";
        assert_eq!(nfd_vi.chars().count(), 7);
        assert_eq!(display_width_up_to(nfd_vi, 7), 5);
        assert_eq!(display_width_up_to(nfd_vi, 5), 3); // "tie\u{0302}\u{0301}" = 3 cols

        // CJK wide chars: "日本語ab" = 5 chars, 8 visual cols (2+2+2+1+1)
        let cjk = "日本語ab";
        assert_eq!(display_width_up_to(cjk, 2), 4);
        assert_eq!(display_width_up_to(cjk, 3), 6);
        assert_eq!(display_width_up_to(cjk, 5), 8);
        assert_eq!(visual_col_to_char_idx(cjk, 4), 2);
        assert_eq!(visual_col_to_char_idx(cjk, 6), 3);
        assert_eq!(visual_col_to_char_idx(cjk, 7), 4);

        // Render FileEditor with cursor after "日本語" (char_col=3 -> visual width 6!)
        let dir = std::env::temp_dir().join(format!("kgsh_ed_uni_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        let (tx, _rx) = mpsc::unbounded_channel();
        let bridge = PythonBridge::discover(None);
        let mut app = App::new(dir.clone(), "1".into(), bridge, tx);
        app.modal = Some(Modal::FileEditor(EditorModalState {
            is_local: true,
            is_new: false,
            path: TextField::new("notes.txt"),
            lines: vec![cjk.into(), nfd_vi.into()],
            cur_row: 0,
            cur_col: 3, // right after "日本語"
            ..Default::default()
        }));

        let mut terminal = Terminal::new(TestBackend::new(120, 32)).unwrap();
        terminal.draw(|f| crate::ui::render(f, &mut app)).unwrap();
        let pos = terminal.get_cursor_position().unwrap();
        let code_x = app.rects.editor_code_rect.x;
        // Visual cursor MUST be at code_x + 6 (NOT code_x + 3!)
        assert_eq!(pos.x, code_x + 6);

        // Mouse click at visual col 4 on row 0 ("日本語ab") maps to char_col = 2 (after "日本")
        let body = app.rects.editor_body_rect;
        app.handle_mouse(MouseEvent {
            kind: MouseEventKind::Down(MouseButton::Left),
            column: code_x + 4,
            row: body.y,
            modifiers: KeyModifiers::NONE,
        });
        if let Some(Modal::FileEditor(ref m)) = app.modal {
            assert_eq!(m.cur_row, 0);
            assert_eq!(m.cur_col, 2);
        }

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn test_v11_attached_badge_renders_in_header_remote_pane_and_workers_modal() {
        use ratatui::backend::TestBackend;
        use ratatui::Terminal;

        let dir = std::env::temp_dir().join(format!("kgsh_att_ui_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        let (tx, _rx) = mpsc::unbounded_channel();
        let bridge = PythonBridge::discover(None);
        let mut app = App::new(dir.clone(), "1".into(), bridge, tx);
        app.sessions.insert(
            "1".into(),
            ActiveSession {
                session_id: "att_1".into(),
                worker_token: "tok".into(),
                tunnel_url: "https://kkb-production.jupyter-proxy.kaggle.net/k/999/secret/proxy/8765".into(),
                slot: "1".into(),
                mode: "live".into(),
                accelerator: "NvidiaTeslaT4".into(),
                attached: true,
                ..Default::default()
            },
        );
        app.handle_msg(AppMsg::MonitorOk {
            slot: "1".into(),
            rtt_ms: 18.0,
            payload: MonitorPayload::default(),
        });
        assert!(app.status_line.contains("[ATTACHED]"));

        // Cockpit header + DualFiles remote title + Workers modal all render [ATTACHED]
        let mut terminal = Terminal::new(TestBackend::new(140, 36)).unwrap();
        terminal.draw(|f| crate::ui::render(f, &mut app)).unwrap();
        let cockpit_txt: String = terminal.backend().buffer().content.iter().map(|c| c.symbol()).collect();
        assert!(cockpit_txt.contains("[ATTACHED]"));

        app.apply_preset(Preset::DualFiles);
        terminal.draw(|f| crate::ui::render(f, &mut app)).unwrap();
        let files_txt: String = terminal.backend().buffer().content.iter().map(|c| c.symbol()).collect();
        assert!(files_txt.contains("slot=1 [ATTACHED]"));

        app.open_workers_modal(0);
        app.handle_msg(AppMsg::ClusterRows(vec![ClusterRow {
            slot: "1".into(),
            mode: "live".into(),
            attached: true,
            accelerator: "NvidiaTeslaT4".into(),
            state: "ONLINE".into(),
            compute: "CPU 5%".into(),
            ram: "2.0/30.0G".into(),
            jobs: "0 run / 0".into(),
            drain: "notebook".into(),
            rtt: "18 ms".into(),
        }]));
        terminal.draw(|f| crate::ui::render(f, &mut app)).unwrap();
        let workers_txt: String = terminal.backend().buffer().content.iter().map(|c| c.symbol()).collect();
        assert!(workers_txt.contains("[ATTACHED]"));
        assert!(workers_txt.contains("notebook"));

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn test_v11_transfer_progress_display_and_esc_cancel() {
        use crate::worker::CancelToken;
        use ratatui::backend::TestBackend;
        use ratatui::Terminal;

        let dir = std::env::temp_dir().join(format!("kgsh_tr_ui_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        let (tx, _rx) = mpsc::unbounded_channel();
        let bridge = PythonBridge::discover(None);
        let mut app = App::new(dir.clone(), "1".into(), bridge, tx);
        app.input_focus = InputFocus::None;

        let tid = app.begin_task("Push weights.pt");
        let cancel = CancelToken::new();
        app.active_transfers.push(ActiveTransfer {
            task_id: tid,
            label: "Push weights.pt".into(),
            is_push: true,
            bytes_done: 0,
            bytes_total: 0,
        });
        app.transfer_cancels.insert(tid, cancel.clone());

        // Progress message updates MB & %
        app.handle_msg(AppMsg::TransferProgress {
            task_id: tid,
            bytes_done: 50 * 1024 * 1024,
            bytes_total: 100 * 1024 * 1024,
        });

        let mut terminal = Terminal::new(TestBackend::new(140, 32)).unwrap();
        terminal.draw(|f| crate::ui::render(f, &mut app)).unwrap();
        let screen: String = terminal.backend().buffer().content.iter().map(|c| c.symbol()).collect();
        assert!(screen.contains("50.0/100.0MB (50%)") || screen.contains("50.0/100.0 MB (50%)"));
        assert!(screen.contains("Esc cancel"));

        // Pressing Esc in NAV mode cancels the active transfer token!
        assert!(!cancel.is_cancelled());
        app.handle_key(ke(KeyCode::Esc, KeyModifiers::NONE));
        assert!(cancel.is_cancelled());

        // TransferCancelled cleans up active_transfers and active_tasks
        app.handle_msg(AppMsg::TransferCancelled {
            task_id: tid,
            msg: "Cancelled Push weights.pt".into(),
        });
        assert!(app.active_transfers.is_empty());
        assert!(app.active_tasks.is_empty());

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn test_v12_quick_attach_transport_queue_retry_and_redaction() {
        use ratatui::backend::TestBackend;
        use ratatui::Terminal;

        // 1. Queue Retry parser edge cases & hard cap <= 3
        assert_eq!(parse_queue_retry(""), (0, 0));
        assert_eq!(parse_queue_retry("180/3"), (180, 3));
        assert_eq!(parse_queue_retry("120/9"), (120, 3));
        assert_eq!(parse_queue_retry("90"), (90, 2));
        assert_eq!(parse_queue_retry("0/3"), (0, 0));
        assert_eq!(parse_queue_retry("180/0"), (0, 0));

        let dir = std::env::temp_dir().join(format!("kgsh_v12_attach_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();

        // Self-contained stdlib-only Python stub bridge (ZERO pip deps!).
        // Supports BOTH `--daemon` NDJSON-RPC mode AND one-shot `<action>` fallback
        // (matching `kaggle_mcp.bridge`), because `PythonBridge::call` transparently
        // falls back to `call_oneshot` whenever a concurrent call waits > DAEMON_LOCK_WAIT_MS
        // (500ms) on a busy or cold-starting daemon (common on Windows CI runners).
        let stub = dir.join("v12_stub_bridge.py");
        let calls_dir = dir.join("calls");
        std::fs::create_dir_all(&calls_dir).unwrap();
        std::fs::write(
            &stub,
            format!(
                r#"import json, os, sys
calls_dir = {calls_dir:?}
seq = 0

def record(act, payload):
    global seq
    seq += 1
    tmp = os.path.join(calls_dir, f".{{os.getpid()}}_{{seq}}.tmp")
    dst = os.path.join(calls_dir, f"{{os.getpid()}}_{{seq}}_{{act}}.json")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({{"action": act, "payload": payload}}))
    os.replace(tmp, dst)

def handle(act, payload, req_id=None):
    record(act, payload)
    if act == "attach":
        data = {{"slot": payload.get("slot", "1"), "attached": True, "accelerator": "NvidiaL4"}}
    elif act == "boot":
        data = {{"slot": "1", "ok": True}}
    else:
        data = {{}}
    resp = {{"ok": True, "data": data}}
    if req_id is not None:
        resp["id"] = req_id
    return resp

act_arg = sys.argv[1] if len(sys.argv) > 1 else ""
if act_arg == "--daemon":
    while True:
        raw = sys.stdin.buffer.readline()
        if not raw:
            break
        if not raw.strip():
            continue
        req = json.loads(raw.decode("utf-8"))
        resp = handle(req.get("action"), req.get("payload") or {{}}, req.get("id"))
        sys.stdout.buffer.write((json.dumps(resp) + "\n").encode("ascii"))
        sys.stdout.buffer.flush()
    os._exit(0)

raw_in = sys.stdin.buffer.read().decode("utf-8").strip()
payload = json.loads(raw_in) if raw_in else {{}}
resp = handle(act_arg, payload)
sys.stdout.buffer.write((json.dumps(resp) + "\n").encode("ascii"))
sys.stdout.buffer.flush()
"#,
                calls_dir = calls_dir.to_string_lossy().to_string()
            ),
        )
        .unwrap();

        let repo = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .expect("tui parent is repo root")
            .to_path_buf();
        let win_py = repo.join(".venv").join("Scripts").join("python.exe");
        let posix_py = repo.join(".venv").join("bin").join("python");
        let py = if win_py.is_file() {
            win_py.to_string_lossy().to_string()
        } else if posix_py.is_file() {
            posix_py.to_string_lossy().to_string()
        } else if cfg!(windows) {
            "python".to_string()
        } else {
            "python3".to_string()
        };
        let bridge = PythonBridge::with_custom_args(
            py,
            None,
            dir.clone(),
            vec![stub.to_string_lossy().to_string()],
        );
        let (tx, mut rx) = mpsc::unbounded_channel();
        let mut app = App::new(dir.clone(), "1".into(), bridge.clone(), tx);

        // 2. Tab 1: Select Transport (Direct) & Queue Retry ("180/3") and submit boot
        app.open_workers_modal(1);
        for _ in 0..3 {
            app.handle_key(ke(KeyCode::Down, KeyModifiers::NONE));
        }
        assert!(matches!(app.modal, Some(Modal::Workers(ref m)) if m.field_idx == 3));
        app.handle_key(ke(KeyCode::Right, KeyModifiers::NONE)); // auto -> direct
        assert!(matches!(app.modal, Some(Modal::Workers(ref m)) if m.transport_idx == 1));

        // Move to Queue Retry field (idx 9) and type "180/3"
        for _ in 0..6 {
            app.handle_key(ke(KeyCode::Down, KeyModifiers::NONE));
        }
        assert!(matches!(app.modal, Some(Modal::Workers(ref m)) if m.field_idx == 9));
        for ch in "180/3".chars() {
            app.handle_key(ke(KeyCode::Char(ch), KeyModifiers::NONE));
        }

        // Render Tab 1 on both normal and narrow viewports
        let mut term = Terminal::new(TestBackend::new(140, 36)).unwrap();
        term.draw(|f| crate::ui::render(f, &mut app)).unwrap();
        let tab1_screen: String = term.backend().buffer().content.iter().map(|c| c.symbol()).collect();
        assert!(tab1_screen.contains("3 Quick Attach"));
        assert!(tab1_screen.contains("Direct (12s Interactive Pool)"));
        assert!(tab1_screen.contains("180/3"));

        // Press Enter on Tab 1 -> triggers boot with transport="direct", queue_timeout_sec=180, queue_retries=3
        app.handle_key(ke(KeyCode::Enter, KeyModifiers::NONE));
        assert!(app.modal.is_none());

        // 3. Tab 2: Quick Attach with raw secret proxy URL + redaction checks
        let secret_tok = "SECRET_TUI_PROXY_TOKEN_XYZ";
        let secret_qs = "SECRET_QS_TOK_999";
        let raw_url = format!(
            "https://kkb-production.jupyter-proxy.kaggle.net/k/777/{}/proxy?token={}",
            secret_tok, secret_qs
        );

        app.open_workers_modal(2);
        app.handle_paste(raw_url.clone());
        // Move to Target Slot (field 1) -> set "2", then Force Replace (field 2) -> Space toggles true
        app.handle_key(ke(KeyCode::Down, KeyModifiers::NONE));
        app.handle_key(ke(KeyCode::Backspace, KeyModifiers::NONE));
        app.handle_key(ke(KeyCode::Char('2'), KeyModifiers::NONE));
        app.handle_key(ke(KeyCode::Down, KeyModifiers::NONE));
        app.handle_key(ke(KeyCode::Char(' '), KeyModifiers::NONE));

        // Render Tab 2 -> token-scrubbed preview visible
        term.draw(|f| crate::ui::render(f, &mut app)).unwrap();
        let tab2_screen: String = term.backend().buffer().content.iter().map(|c| c.symbol()).collect();
        assert!(tab2_screen.contains("/k/777/***/proxy"));

        // Submit Quick-Attach via Enter -> task label, conduit & toast MUST NEVER contain secret tokens!
        app.handle_key(ke(KeyCode::Enter, KeyModifiers::NONE));
        assert!(app.modal.is_none());
        for (_, lbl) in &app.active_tasks {
            assert!(!lbl.contains(secret_tok));
            assert!(!lbl.contains(secret_qs));
        }
        assert!(!app.conduit.summary.contains(secret_tok));
        if let Some(ref toast) = app.toast {
            assert!(!toast.text.contains(secret_tok));
            assert!(!toast.text.contains(secret_qs));
        }

        // Wait for both stub bridge calls (boot + attach) to finish.
        // Use a generous 15s deadline for slower CI runners while exiting immediately once both complete.
        let mut saw_boot = false;
        let mut saw_attach = false;
        let mut saw_boot_err = false;
        let mut saw_attach_err = false;
        let mut seen_msgs: Vec<String> = Vec::new();
        let deadline = Instant::now() + Duration::from_secs(15);
        while Instant::now() < deadline
            && !((saw_boot || saw_boot_err) && (saw_attach || saw_attach_err))
        {
            if let Ok(Some(msg)) = tokio::time::timeout(Duration::from_millis(200), rx.recv()).await {
                match &msg {
                    AppMsg::BootDone(s) => {
                        saw_boot = true;
                        seen_msgs.push(format!("BootDone({s})"));
                    }
                    AppMsg::AttachDone { slot, msg: m } => {
                        saw_attach = true;
                        seen_msgs.push(format!("AttachDone(slot={slot}, msg={m})"));
                    }
                    AppMsg::Toast { text, is_err } => {
                        if *is_err {
                            if text.starts_with("Boot failed:") {
                                saw_boot_err = true;
                            } else if text.starts_with("Attach failed:") {
                                saw_attach_err = true;
                            }
                        }
                        seen_msgs.push(format!("Toast(is_err={is_err}, text={text:?})"));
                    }
                    AppMsg::TaskFinished(id) => {
                        seen_msgs.push(format!("TaskFinished({id})"));
                    }
                    _ => {
                        seen_msgs.push("OtherAppMsg".to_string());
                    }
                }
                app.handle_msg(msg);
            }
        }
        assert!(
            saw_boot,
            "expected BootDone from stub bridge (python={:?}, saw_attach={}, seen_msgs={:?})",
            bridge.python_exe, saw_attach, seen_msgs
        );
        assert!(
            saw_attach,
            "expected AttachDone from stub bridge (python={:?}, saw_boot={}, seen_msgs={:?})",
            bridge.python_exe, saw_boot, seen_msgs
        );

        let mut calls: Vec<serde_json::Value> = Vec::new();
        for ent in std::fs::read_dir(&calls_dir).unwrap() {
            let path = ent.unwrap().path();
            if path.extension().and_then(|s| s.to_str()) == Some("json") {
                let raw = std::fs::read_to_string(&path).unwrap();
                if let Ok(v) = serde_json::from_str(&raw) {
                    calls.push(v);
                }
            }
        }
        let boot_call = calls
            .iter()
            .find(|c| c["action"] == "boot")
            .unwrap_or_else(|| panic!("boot recorded; calls={calls:?}"));
        assert_eq!(boot_call["payload"]["transport"], "direct");
        assert_eq!(boot_call["payload"]["queue_timeout_sec"], 180);
        assert_eq!(boot_call["payload"]["queue_retries"], 3);

        let attach_call = calls
            .iter()
            .find(|c| c["action"] == "attach")
            .unwrap_or_else(|| panic!("attach recorded; calls={calls:?}"));
        assert_eq!(attach_call["payload"]["link"], raw_url);
        assert_eq!(attach_call["payload"]["slot"], "2");
        assert_eq!(attach_call["payload"]["force"], true);

        // Verify `:attach <url>` in shell prompt redacts command history!
        app.prompt.set(format!(":attach {} -s 2", raw_url));
        app.submit_prompt();
        assert!(!app.cmd_history.last().unwrap().contains(secret_tok));
        assert!(!app.cmd_history.last().unwrap().contains(secret_qs));

        // Verify error toast & activity feed also redact proxy URL tokens defensively
        app.notify(format!("Attach failed: {}", raw_url), true);
        assert!(!app.toast.as_ref().unwrap().text.contains(secret_tok));
        assert!(!app.toast.as_ref().unwrap().text.contains(secret_qs));

        bridge.shutdown().await;
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_v12_loss_sparkline_parser_scientific_nan_inf_huge_and_bounded() {
        let mut metrics = JobMetricsState::default();

        // Standard + scientific notation + percentage + JSON-style
        metrics.ingest_line("Epoch 1 | loss=0.8421 train_loss=0.91 val_loss=0.77 acc=88.5% lr=1.2e-4");
        metrics.ingest_line(r#"{"loss": 4.25e-1, "val_acc": 0.912, "lr": 3.5E-05}"#);

        assert_eq!(metrics.series["loss"].len(), 2);
        assert!((metrics.series["loss"][0] - 0.8421).abs() < 1e-6);
        assert!((metrics.series["loss"][1] - 0.425).abs() < 1e-6);
        assert!((metrics.series["lr"][0] - 1.2e-4).abs() < 1e-9);
        assert!((metrics.series["lr"][1] - 3.5e-5).abs() < 1e-9);
        assert!((metrics.series["acc"][0] - 88.5).abs() < 1e-6);
        assert!((metrics.series["val_acc"][0] - 0.912).abs() < 1e-6);

        // NaN, Inf, -Inf, overflow (1e309), and junk tokens MUST NOT enter numeric series or panic
        metrics.ingest_line("Epoch 3 | loss=NaN val_loss=inf train_loss=-inf lr=1e309 acc=abc123");
        assert_eq!(metrics.series["loss"].len(), 2); // NaN rejected from deque
        assert!(metrics.latest_values["loss"].is_nan());
        assert!(metrics.latest_values["val_loss"].is_infinite());
        assert!(metrics.latest_values["train_loss"].is_infinite());
        assert!(metrics.latest_values["lr"].is_infinite());

        let sp = metrics.sparkline_data().expect("sparkline still valid from finite points");
        assert_eq!(sp.key, "loss");
        assert_eq!(sp.bars.len(), 2);
        assert!(sp.bars.iter().all(|&b| (1..=100).contains(&b)));

        // Extreme finite range [-1e308, 1e308] where max - min overflows f64 -> no panic!
        let mut huge = JobMetricsState::default();
        huge.ingest_line("loss=-1e308");
        huge.ingest_line("loss=1e308");
        let sp_huge = huge.sparkline_data().expect("huge finite span scales safely");
        assert_eq!(sp_huge.bars, vec![1, 100]);

        // Constant series scales cleanly to midpoint
        let mut flat = JobMetricsState::default();
        flat.ingest_line("loss=0.5");
        flat.ingest_line("loss=0.5");
        let sp_flat = flat.sparkline_data().unwrap();
        assert_eq!(sp_flat.bars, vec![51, 51]);

        // Bounded rolling deque capped at MAX_METRIC_POINTS (60)
        let mut bounded = JobMetricsState::default();
        for step in 0..100 {
            bounded.ingest_line(&format!("step={} loss={:.4}", step, 1.0 / (step as f64 + 1.0)));
        }
        assert_eq!(bounded.series["loss"].len(), MAX_METRIC_POINTS);
        assert!((bounded.series["loss"][0] - (1.0 / 41.0)).abs() < 1e-4);
    }

    #[tokio::test]
    async fn test_v12_loss_sparkline_renders_in_f3_jobs_and_clears_on_job_switch() {
        use crate::worker::{JobInfo, LogChunk};
        use ratatui::backend::TestBackend;
        use ratatui::Terminal;

        let dir = std::env::temp_dir().join(format!("kgsh_v12_spark_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        let (tx, _rx) = mpsc::unbounded_channel();
        let bridge = PythonBridge::discover(None);
        let mut app = App::new(dir.clone(), "1".into(), bridge, tx);
        app.apply_preset(Preset::Jobs);

        app.handle_msg(AppMsg::MonitorOk {
            slot: "1".into(),
            rtt_ms: 15.0,
            payload: MonitorPayload {
                jobs: vec![
                    JobInfo {
                        job_id: "job_a".into(),
                        name: "train_a".into(),
                        status: "running".into(),
                        started_at: 20.0,
                        ..Default::default()
                    },
                    JobInfo {
                        job_id: "job_b".into(),
                        name: "train_b".into(),
                        status: "completed".into(),
                        started_at: 10.0,
                        ..Default::default()
                    },
                ],
                log_chunk: Some(LogChunk {
                    chunk: "ep=1 loss=0.90 lr=1.2e-4\nep=2 loss=0.55 val_loss=0.61 acc=0.89\nep=3 loss=NaN\n".into(),
                    next_offset: 90,
                    replace: true,
                }),
                ..Default::default()
            },
        });

        let mut term = Terminal::new(TestBackend::new(140, 32)).unwrap();
        term.draw(|f| crate::ui::render(f, &mut app)).unwrap();
        let screen: String = term.backend().buffer().content.iter().map(|c| c.symbol()).collect();
        assert!(screen.contains("METRICS"));
        assert!(screen.contains("loss=NaN"));
        assert!(screen.contains("val_loss=0.6100"));
        assert!(screen.contains("lr=1.20e-4"));

        // Switching selected job clears old job's metrics
        app.handle_key(ke(KeyCode::Down, KeyModifiers::NONE));
        assert_eq!(app.selected_job_id, "job_b");
        assert!(!app.job_metrics.has_any());

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn test_v12_copilot_shell_modes_alt123_and_human_ctrl_c_isolation() {
        use crate::worker::PtyLive;
        use ratatui::backend::TestBackend;
        use ratatui::Terminal;
        use std::collections::BTreeMap;

        let dir = std::env::temp_dir().join(format!("kgsh_v12_copilot_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        let (tx, _rx) = mpsc::unbounded_channel();
        let bridge = PythonBridge::discover(None);
        let mut app = App::new(dir.clone(), "1".into(), bridge, tx);

        app.push_activity(ActivityEvent {
            ts: 1.0,
            slot: "1".into(),
            caller: "tui".into(),
            kind: "term_exec".into(),
            summary: "$ human_tui_cmd".into(),
            detail: "human_tui_output".into(),
            exit_code: Some(0),
            ..Default::default()
        });
        app.push_activity(ActivityEvent {
            ts: 2.0,
            slot: "1".into(),
            caller: "shell".into(),
            kind: "term_exec".into(),
            summary: "$ human_shell_cmd".into(),
            detail: "human_shell_output".into(),
            exit_code: Some(0),
            ..Default::default()
        });
        app.push_activity(ActivityEvent {
            ts: 3.0,
            slot: "1".into(),
            caller: "mcp".into(),
            kind: "term_exec".into(),
            summary: "$ agent_mcp_cmd".into(),
            detail: "agent_mcp_output".into(),
            exit_code: Some(0),
            ..Default::default()
        });

        // Worker reports ONLY Agent PTY running (`default` session); Human `running_exec` must stay None!
        let mut live_map = BTreeMap::new();
        live_map.insert(
            "default".to_string(),
            PtyLive {
                running: true,
                session: "default".into(),
                command: "python3 agent_eval.py".into(),
                elapsed_sec: 4.2,
                output: "AGENT_LIVE_STREAM_LINE".into(),
            },
        );
        app.handle_msg(AppMsg::MonitorOk {
            slot: "1".into(),
            rtt_ms: 14.0,
            payload: MonitorPayload {
                pty_sessions_live: live_map,
                ..Default::default()
            },
        });
        assert!(app.running_exec.is_none());
        assert!(app.agent_live_exec.is_some());

        let mut term = Terminal::new(TestBackend::new(140, 32)).unwrap();

        // Alt+1 Unified shows both Human & Agent activities + Agent Live
        assert_eq!(app.shell_view_mode, ShellViewMode::Unified);
        assert_eq!(app.visible_shell_activities().len(), 3);
        term.draw(|f| crate::ui::render(f, &mut app)).unwrap();
        let unified_txt: String = term.backend().buffer().content.iter().map(|c| c.symbol()).collect();
        assert!(unified_txt.contains("[Alt+1 Unified]"));
        assert!(unified_txt.contains("human_tui_cmd"));
        assert!(unified_txt.contains("agent_mcp_cmd"));
        assert!(unified_txt.contains("AGENT_LIVE_STREAM_LINE"));

        // Alt+2 Human filters strictly to caller == "tui" || "shell" and hides Agent Live output
        app.handle_key(ke(KeyCode::Char('2'), KeyModifiers::ALT));
        assert_eq!(app.shell_view_mode, ShellViewMode::Human);
        assert_eq!(app.visible_shell_activities().len(), 2);
        term.draw(|f| crate::ui::render(f, &mut app)).unwrap();
        let human_txt: String = term.backend().buffer().content.iter().map(|c| c.symbol()).collect();
        assert!(human_txt.contains("[Alt+2 Human]"));
        assert!(human_txt.contains("human_tui_cmd"));
        assert!(human_txt.contains("human_shell_cmd"));
        assert!(!human_txt.contains("agent_mcp_cmd"));
        assert!(!human_txt.contains("AGENT_LIVE_STREAM_LINE"));

        // Alt+3 Agent Live filters strictly to caller == "mcp" + shows Agent PTY live output
        app.handle_key(ke(KeyCode::Char('3'), KeyModifiers::ALT));
        assert_eq!(app.shell_view_mode, ShellViewMode::AgentLive);
        assert_eq!(app.visible_shell_activities().len(), 1);
        term.draw(|f| crate::ui::render(f, &mut app)).unwrap();
        let agent_txt: String = term.backend().buffer().content.iter().map(|c| c.symbol()).collect();
        assert!(agent_txt.contains("[Alt+3 Agent Live]"));
        assert!(agent_txt.contains("agent_mcp_cmd"));
        assert!(agent_txt.contains("AGENT_LIVE_STREAM_LINE"));
        assert!(!agent_txt.contains("human_tui_cmd"));
        assert!(!agent_txt.contains("human_shell_cmd"));

        // Pressing Ctrl+C in AgentLive view with no Human running_exec MUST NOT trigger interrupt!
        app.toast = None;
        app.input_focus = InputFocus::None;
        app.handle_key(ke(KeyCode::Char('c'), KeyModifiers::CONTROL));
        assert!(app.toast.is_none());
        assert!(app.agent_live_exec.is_some());

        // Alt+1 returns to Unified
        app.handle_key(ke(KeyCode::Char('1'), KeyModifiers::ALT));
        assert_eq!(app.shell_view_mode, ShellViewMode::Unified);

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn test_v12_proactive_disk_ram_warnings_and_oom_diagnostics_render() {
        use crate::worker::{DiagnosticInfo, DiskInfo, JobInfo, RamInfo};
        use ratatui::backend::TestBackend;
        use ratatui::Terminal;

        let dir = std::env::temp_dir().join(format!("kgsh_v12_diag_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        let (tx, _rx) = mpsc::unbounded_channel();
        let bridge = PythonBridge::discover(None);
        let mut app = App::new(dir.clone(), "1".into(), bridge, tx);

        app.handle_msg(AppMsg::MonitorOk {
            slot: "1".into(),
            rtt_ms: 21.0,
            payload: MonitorPayload {
                status: WorkerStatus {
                    ram: RamInfo { used_gb: 28.0, total_gb: 31.4 },
                    disk_working: DiskInfo { used_gb: 16.8, free_gb: 2.7, total_gb: 19.5 },
                    cgroup_ram_pct: 89.2,
                    disk_working_pct: 86.2,
                    diagnostics: Some(DiagnosticInfo {
                        code: "CUDA_VRAM_OOM".into(),
                        message: "CUDA out of memory".into(),
                        severity: "critical".into(),
                    }),
                    ..Default::default()
                },
                jobs: vec![JobInfo {
                    job_id: "job_oom".into(),
                    name: "train_xl".into(),
                    status: "failed".into(),
                    runtime_sec: 45.0,
                    started_at: 100.0,
                    diagnostics: Some(DiagnosticInfo {
                        code: "HOST_RAM_OOM".into(),
                        message: "Process killed by cgroup OOM (exit 137)".into(),
                        severity: "critical".into(),
                    }),
                    ..Default::default()
                }],
                ..Default::default()
            },
        });

        let mut term = Terminal::new(TestBackend::new(160, 32)).unwrap();
        term.draw(|f| crate::ui::render(f, &mut app)).unwrap();
        let buf = term.backend().buffer();
        let cockpit: String = buf.content.iter().map(|c| c.symbol()).collect();
        assert!(cockpit.contains("RAM 28.0/31.4G (89%!)"));
        assert!(cockpit.contains("Disk 16.8/19.5G (86%!)"));
        assert!(cockpit.contains("[CUDA_VRAM_OOM]"));
        // Verify amber WARN color on Disk >= 85% and RAM >= 88% in telemetry row (y=1)
        let row1_has_warn = (0..160u16).any(|x| {
            buf.cell((x, 1))
                .map(|c| c.fg == crate::file_icons::WARN)
                .unwrap_or(false)
        });
        assert!(row1_has_warn, "expected amber WARN highlight on Disk>=85% / RAM>=88%");

        // Verify red ERR color when Disk >= 95% and WORKING_DISK_FULL diagnostic badge renders
        app.worker_status.disk_working_pct = 98.4;
        app.worker_status.diagnostics = Some(DiagnosticInfo {
            code: "WORKING_DISK_FULL".into(),
            message: "/kaggle/working almost full".into(),
            severity: "critical".into(),
        });
        term.draw(|f| crate::ui::render(f, &mut app)).unwrap();
        let buf_crit = term.backend().buffer();
        let cockpit_crit: String = buf_crit.content.iter().map(|c| c.symbol()).collect();
        assert!(cockpit_crit.contains("(98%!)"));
        assert!(cockpit_crit.contains("[WORKING_DISK_FULL]"));
        let row1_has_err = (0..160u16).any(|x| {
            buf_crit
                .cell((x, 1))
                .map(|c| c.fg == crate::file_icons::ERR)
                .unwrap_or(false)
        });
        assert!(row1_has_err, "expected red ERR highlight on Disk>=95% / critical diagnostic");

        // Verify F3 Jobs view shows per-job HOST_RAM_OOM diagnostic banner & table badge
        app.apply_preset(Preset::Jobs);
        term.draw(|f| crate::ui::render(f, &mut app)).unwrap();
        let jobs_screen: String = term.backend().buffer().content.iter().map(|c| c.symbol()).collect();
        assert!(jobs_screen.contains("[HOST_RAM_OOM]"));
        assert!(jobs_screen.contains("cgroup OOM"));

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_started_instant_from_elapsed_handles_non_finite_and_huge_values() {
        for edge in [f64::NAN, f64::INFINITY, f64::NEG_INFINITY, -10.0, 1e300, 1e12, 0.0, 1.5] {
            let started = started_instant_from_elapsed(edge);
            assert!(started <= Instant::now());
        }
    }


