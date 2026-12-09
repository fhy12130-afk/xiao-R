#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use tauri::menu::{MenuBuilder, MenuItemBuilder, PredefinedMenuItem, SubmenuBuilder};
use tauri::Manager;
use url::Url;

#[cfg(target_os = "windows")]
const LAUNCHER_CONFIG_URL: &str = "http://tauri.localhost/?config=1";

#[cfg(not(target_os = "windows"))]
const LAUNCHER_CONFIG_URL: &str = "tauri://localhost/?config=1";

fn main() {
    tauri::Builder::default()
        .setup(|app| {
            let change_url = MenuItemBuilder::with_id("change_url", "设置中枢地址…")
                .accelerator("CmdOrCtrl+,")
                .build(app)?;
            let reload = MenuItemBuilder::with_id("reload", "重新加载")
                .accelerator("CmdOrCtrl+R")
                .build(app)?;
            let go_back = MenuItemBuilder::with_id("go_back", "后退")
                .accelerator("Alt+Left")
                .build(app)?;
            let go_forward = MenuItemBuilder::with_id("go_forward", "前进")
                .accelerator("Alt+Right")
                .build(app)?;
            let quit = PredefinedMenuItem::quit(app, Some("退出 Router"))?;

            let app_menu = SubmenuBuilder::new(app, "Router")
                .item(&change_url)
                .separator()
                .item(&quit)
                .build()?;

            let edit_menu = SubmenuBuilder::new(app, "编辑")
                .undo()
                .redo()
                .separator()
                .cut()
                .copy()
                .paste()
                .select_all()
                .build()?;

            let view_menu = SubmenuBuilder::new(app, "视图")
                .item(&reload)
                .separator()
                .item(&go_back)
                .item(&go_forward)
                .build()?;

            let menu = MenuBuilder::new(app)
                .item(&app_menu)
                .item(&edit_menu)
                .item(&view_menu)
                .build()?;

            app.set_menu(menu)?;

            app.on_menu_event(|app_handle, event| {
                let Some(win) = app_handle.get_webview_window("main") else {
                    return;
                };
                match event.id().as_ref() {
                    "change_url" => {
                        if let Ok(u) = Url::parse(LAUNCHER_CONFIG_URL) {
                            let _ = win.navigate(u);
                        }
                    }
                    "reload" => {
                        let _ = win.eval("window.location.reload()");
                    }
                    "go_back" => {
                        let _ = win.eval("window.history.back()");
                    }
                    "go_forward" => {
                        let _ = win.eval("window.history.forward()");
                    }
                    _ => {}
                }
            });

            Ok(())
        })
        .run(tauri::generate_context!())
        .expect("error while running Router desktop application");
}
