#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

//! Desktop shell: one native window around the bundled UI, plus the Python Core.
//!
//! Lifecycle:
//! - If a healthy Core already answers on 127.0.0.1:<port>, reuse it (e.g. `python run.py serve`).
//! - Otherwise start the bundled `abs-core` sidecar. The window opens right away; the UI shows
//!   「正在连接秘书」 and polls /api/v1/health until the Core is ready.
//! - Core output goes to <app log dir>/core.log (macOS: ~/Library/Logs/com.abs-lab.desktop/).
//! - On exit, only a Core this shell started is stopped: SIGTERM first, then kill.
//! - The Core keeps its default data dir (~/.abs-lab, or ABS_DATA_DIR if set), shared with the CLI,
//!   so ~/.abs-lab/config.env (model keys, ABS_VAULT_DIR) also applies to the app.

use std::fs::{self, File, OpenOptions};
use std::io::{Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::Mutex;
use std::time::Duration;

use tauri::{AppHandle, Manager, RunEvent};

struct CoreChild(Mutex<Option<Child>>);

const DEFAULT_CORE_PORT: u16 = 8765;

/// A TCP listener is not enough: another local service could happen to occupy
/// the port. Only reuse a listener that speaks the ABS health contract.
fn core_is_healthy(port: u16) -> bool {
    let address = SocketAddr::from(([127, 0, 0, 1], port));
    let Ok(mut stream) = TcpStream::connect_timeout(&address, Duration::from_millis(250)) else {
        return false;
    };
    let _ = stream.set_read_timeout(Some(Duration::from_millis(400)));
    let _ = stream.set_write_timeout(Some(Duration::from_millis(250)));
    let request = b"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n";
    if stream.write_all(request).is_err() {
        return false;
    }
    let mut response = Vec::with_capacity(1024);
    let mut chunk = [0_u8; 1024];
    let deadline = std::time::Instant::now() + Duration::from_millis(400);
    while response.len() < 4096 && std::time::Instant::now() < deadline {
        match stream.read(&mut chunk) {
            Ok(0) => return matches_core_health(&response),
            Ok(read) => response.extend_from_slice(&chunk[..read]),
            Err(_) => return false,
        }
    }
    false
}

fn matches_core_health(response: &[u8]) -> bool {
    let Ok(response) = std::str::from_utf8(response) else {
        return false;
    };
    let Some((status, body)) = response.split_once("\r\n\r\n") else {
        return false;
    };
    status.starts_with("HTTP/1.1 200 ")
        && body == r#"{"service":"abs-lab-core","status":"ok"}"#
}

#[cfg(test)]
mod health_tests {
    use super::matches_core_health;

    #[test]
    fn only_accepts_the_public_core_probe() {
        assert!(matches_core_health(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n{\"service\":\"abs-lab-core\",\"status\":\"ok\"}"
        ));
        assert!(!matches_core_health(b"HTTP/1.1 200 OK\r\n\r\n{\"ok\":true,\"status\":\"ok\"}"));
        assert!(!matches_core_health(b"HTTP/1.1 401 Unauthorized\r\n\r\n{\"service\":\"abs-lab-core\",\"status\":\"ok\"}"));
    }
}

fn configured_port() -> u16 {
    std::env::var("ABS_CORE_PORT")
        .ok()
        .and_then(|value| value.parse().ok())
        .filter(|port: &u16| *port > 0)
        .unwrap_or(DEFAULT_CORE_PORT)
}

/// Tauri copies each `externalBin` next to the app executable (Contents/MacOS on
/// macOS, the install dir on Windows) and strips the target-triple suffix.
/// Resource dirs are checked as a fallback for unusual layouts.
fn bundled_core(app: &AppHandle) -> Option<PathBuf> {
    let suffix = if cfg!(windows) { ".exe" } else { "" };
    let mut dirs: Vec<PathBuf> = Vec::new();
    if let Ok(exe) = std::env::current_exe() {
        if let Some(dir) = exe.parent() {
            dirs.push(dir.to_path_buf());
        }
    }
    if let Ok(resources) = app.path().resource_dir() {
        dirs.push(resources.join("binaries"));
        dirs.push(resources);
    }
    for dir in &dirs {
        let plain = dir.join(format!("abs-core{suffix}"));
        if plain.is_file() {
            return Some(plain);
        }
    }
    for dir in &dirs {
        let Ok(entries) = fs::read_dir(dir) else { continue };
        for entry in entries.flatten() {
            let path = entry.path();
            let name = path.file_name().and_then(|n| n.to_str()).unwrap_or("").to_string();
            if path.is_file() && name.starts_with("abs-core-") && !name.ends_with(".json") {
                return Some(path);
            }
        }
    }
    None
}

fn log_file(app: &AppHandle) -> Option<File> {
    let dir = app.path().app_log_dir().ok()?;
    fs::create_dir_all(&dir).ok()?;
    OpenOptions::new().create(true).append(true).open(dir.join("core.log")).ok()
}

fn start_core_if_needed(app: &AppHandle) -> Option<Child> {
    let port = configured_port();
    if core_is_healthy(port) {
        return None;
    }

    // A release bundle contains a PyInstaller sidecar. Development keeps the
    // Python fallback so `tauri dev` still works from a source checkout.
    let (mut command, bundled) = if let Ok(binary) = std::env::var("ABS_CORE_BINARY") {
        (Command::new(binary), true)
    } else if let Some(binary) = bundled_core(app) {
        (Command::new(binary), true)
    } else {
        let repo = std::env::var("ABS_REPO_DIR").unwrap_or_else(|_| {
            PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../..").to_string_lossy().into_owned()
        });
        let configured = std::env::var("ABS_CORE_COMMAND").unwrap_or_else(|_| "python3 run.py".to_string());
        let mut parts = configured.split_whitespace();
        let executable = parts.next()?;
        let mut command = Command::new(executable);
        command.args(parts).current_dir(repo);
        (command, false)
    };

    // The bundled entry point is `run.py`; a custom ABS_CORE_COMMAND may already include `serve`.
    if bundled || !std::env::var("ABS_CORE_COMMAND").unwrap_or_default().split_whitespace().any(|p| p == "serve") {
        command.arg("serve");
    }
    let (stdout, stderr) = match log_file(app) {
        Some(file) => match file.try_clone() {
            Ok(copy) => (Stdio::from(file), Stdio::from(copy)),
            Err(_) => (Stdio::from(file), Stdio::null()),
        },
        None => (Stdio::null(), Stdio::null()),
    };
    command
        .arg("--host")
        .arg("127.0.0.1")
        .arg("--port")
        .arg(port.to_string())
        .env("ABS_CORE_PORT", port.to_string())
        // The Core watches this pid and stops itself if the shell disappears.
        .env("ABS_PARENT_PID", std::process::id().to_string())
        .stdin(Stdio::null())
        .stdout(stdout)
        .stderr(stderr)
        .spawn()
        .map_err(|error| eprintln!("无法启动 Core：{error}"))
        .ok()
}

#[cfg(unix)]
fn request_stop(child: &Child) {
    // SIGTERM lets uvicorn shut down cleanly; the PyInstaller bootloader forwards it.
    let _ = Command::new("kill").arg("-TERM").arg(child.id().to_string()).status();
}

#[cfg(not(unix))]
fn request_stop(_child: &Child) {}

fn stop_core(child: &mut Child) {
    request_stop(child);
    if cfg!(unix) {
        for _ in 0..30 {
            if let Ok(Some(_)) = child.try_wait() {
                return;
            }
            std::thread::sleep(Duration::from_millis(100));
        }
    }
    let _ = child.kill();
    let _ = child.wait();
}

fn main() {
    tauri::Builder::default()
        .plugin(tauri_plugin_notification::init())
        .setup(|app| {
            let child = start_core_if_needed(app.handle());
            app.manage(CoreChild(Mutex::new(child)));
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("error while building abs desktop")
        .run(|app, event| {
            if let RunEvent::Exit = event {
                if let Some(state) = app.try_state::<CoreChild>() {
                    if let Ok(mut guard) = state.0.lock() {
                        if let Some(mut child) = guard.take() {
                            stop_core(&mut child);
                        }
                    }
                }
            }
        });
}
