#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use std::net::{SocketAddr, TcpStream};
use std::process::{Child, Command};
use std::sync::Mutex;
use std::time::Duration;

use tauri::{Manager, RunEvent};

struct CoreChild(Mutex<Option<Child>>);

fn core_is_running(port: u16) -> bool {
    let address = SocketAddr::from(([127, 0, 0, 1], port));
    TcpStream::connect_timeout(&address, Duration::from_millis(250)).is_ok()
}

fn start_core_if_needed() -> Option<Child> {
    let port = std::env::var("ABS_CORE_PORT").ok().and_then(|value| value.parse().ok()).unwrap_or(8765);
    if core_is_running(port) {
        return None;
    }
    let repo = std::env::var("ABS_REPO_DIR").unwrap_or_else(|_| ".".to_string());
    let command = std::env::var("ABS_CORE_COMMAND").unwrap_or_else(|_| "python run.py serve".to_string());
    let mut parts = command.split_whitespace();
    let executable = parts.next()?;
    Command::new(executable)
        .args(parts)
        .current_dir(repo)
        .env("ABS_CORE_PORT", port.to_string())
        .spawn()
        .ok()
}

fn main() {
    tauri::Builder::default()
        .plugin(tauri_plugin_notification::init())
        .plugin(tauri_plugin_shell::init())
        .setup(|app| {
            app.manage(CoreChild(Mutex::new(start_core_if_needed())));
            Ok(())
        })
        .run(tauri::generate_context!(), |app, event| {
            if let RunEvent::Exit = event {
                if let Some(state) = app.try_state::<CoreChild>() {
                    if let Ok(mut child) = state.0.lock() {
                        if let Some(process) = child.as_mut() {
                            let _ = process.kill();
                            let _ = process.wait();
                        }
                        child.take();
                    }
                }
            }
        })
        .expect("error while running abs desktop");
}
